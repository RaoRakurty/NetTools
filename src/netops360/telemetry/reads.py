"""Read helpers and pure parsers used only by the polling exporter.

Sources (all OBSERVED on docker-sonic-vs 202511 build 1290417, full lab):

* interface byte/error counters: iproute2 ``ip -j -s link`` ``stats64`` of the
  SONiC ``EthernetX`` host netdevs. COUNTERS_DB (redis db 2) holds only the
  ``COUNTERS_*_NAME_MAP`` keys on this image: there is no ``COUNTERS:oid:*``
  hash because the PORT flex-counter group is not configured
  (``FLEX_COUNTER_TABLE|PORT`` absent in CONFIG_DB). Enabling it would be a
  config change, which a collector must never make. On sonic-vs the kernel
  forwards traffic through these netdevs, so their counters include routed
  traffic (no ASIC counter claims).
* routes: ``vtysh -c 'show ip route json'`` (prefix -> list of entries; the
  ``selected`` entry with ``protocol`` and active ``nexthops``).
* port admin/oper status: APPL_DB ``PORT_TABLE:<port>``, read for **all**
  ports of a device in ONE ``docker exec``: ``redis-cli -n 0`` reading one
  ``HMGET PORT_TABLE:<port> admin_status oper_status`` line per port from
  stdin. OBSERVED on redis-cli 7.0.15 (same image): non-tty output is exactly
  one line per requested field, a missing field or key is an empty line, and
  an error reply is a line ``ERR ...`` (followed by an empty line), rc 0.
  HMGET is a read; nothing here can write.

Everything else (services, APPL_DB PORT_TABLE status, BGP summary) reuses
:class:`netops360.sonic.client.SonicClient`.

Batched reads (sonic-vm over SSH): a transport that offers ``run_batch`` gets all
of one device's collection commands in ONE remote exec (:func:`prefetch_reads`);
:class:`PrefetchedTransport` then answers the collector's identical canonical
commands from that batch, so the collection logic is the same on both platforms.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from netops360.errors import CommandError, TransportError
from netops360.sonic.parsers import parse_json
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    Transport,
    TransportCapabilities,
    TransportIdentity,
)


@dataclass(frozen=True)
class IfCounters:
    rx_bytes: int
    tx_bytes: int
    rx_errors: int
    tx_errors: int


def parse_ip_link_stats(text: str, ports: Collection[str]) -> dict[str, IfCounters]:
    """``ip -j -s link`` -> {port: IfCounters} for the requested ports that exist."""
    data = parse_json(text, "ip -j -s link")
    if not isinstance(data, list):
        raise CommandError("ip -j -s link JSON is not a list")
    out: dict[str, IfCounters] = {}
    for link in data:
        name = link.get("ifname")
        if name not in ports:
            continue
        stats = link.get("stats64")
        if not isinstance(stats, dict):
            raise CommandError(f"ip -j -s link: {name} has no stats64")
        rx, tx = stats.get("rx", {}), stats.get("tx", {})
        try:
            out[str(name)] = IfCounters(
                rx_bytes=int(rx["bytes"]),
                tx_bytes=int(tx["bytes"]),
                rx_errors=int(rx["errors"]),
                tx_errors=int(tx["errors"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CommandError(f"ip -j -s link: {name} stats64 incomplete ({exc})") from None
    return out


@dataclass(frozen=True)
class SelectedRoute:
    prefix: str
    protocol: str
    next_hops: tuple[str, ...]  # sorted active gateway IPs ("" entries dropped)


def parse_route_table(text: str) -> dict[str, SelectedRoute]:
    """``vtysh -c 'show ip route json'`` -> {prefix: selected route}."""
    data = parse_json(text, "show ip route json")
    if not isinstance(data, dict):
        raise CommandError("show ip route json is not an object")
    out: dict[str, SelectedRoute] = {}
    for prefix, entries in data.items():
        if not isinstance(entries, list):
            raise CommandError(f"show ip route json: {prefix} entries are not a list")
        for e in entries:
            if not isinstance(e, dict) or not e.get("selected"):
                continue
            hops = sorted(
                str(n["ip"])
                for n in e.get("nexthops", [])
                if isinstance(n, dict) and n.get("active") and n.get("ip")
            )
            out[str(prefix)] = SelectedRoute(str(prefix), str(e.get("protocol", "")), tuple(hops))
            break
    return out


# FRR protocol names seen in ``show ip route json``; anything else is "other" so
# the protocol label stays bounded.
ROUTE_PROTOCOLS = ("bgp", "connected", "kernel", "local", "static")


def route_counts(routes: dict[str, SelectedRoute]) -> dict[str, int]:
    counts = dict.fromkeys((*ROUTE_PROTOCOLS, "other"), 0)
    for r in routes.values():
        counts[r.protocol if r.protocol in ROUTE_PROTOCOLS else "other"] += 1
    return counts


PORT_STATUS_FIELDS = ("admin_status", "oper_status")
# Intent port names (EthernetX); anything else would need quoting in the
# redis-cli stdin protocol, so it is refused instead.
_PORT_NAME = re.compile(r"^[A-Za-z0-9_.:-]+$")
# Redis error replies start with an upper-case code (ERR, WRONGTYPE, LOADING...);
# the status values read here are lower-case ("up"/"down") or empty.
_REDIS_ERROR = re.compile(r"^[A-Z][A-Z_-]+ ")


def port_status_script(ports: Sequence[str]) -> str:
    """redis-cli stdin: one read-only HMGET per port, in the given order."""
    for p in ports:
        if not _PORT_NAME.match(p):
            raise CommandError(f"refusing unsafe port name for redis-cli pipeline: {p!r}")
    fields = " ".join(PORT_STATUS_FIELDS)
    return "".join(f"HMGET PORT_TABLE:{p} {fields}\n" for p in ports)


def parse_port_status_pipeline(text: str, ports: Sequence[str]) -> dict[str, dict[str, str]]:
    """Output of :func:`port_status_script` -> {port: {admin_status, oper_status}}.

    A missing field/key is ``""`` (same as ``HGETALL`` + ``.get(field, "")``).
    Any error reply or a line-count mismatch fails the whole read.
    """
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    want = len(ports) * len(PORT_STATUS_FIELDS)
    if len(lines) != want:
        raise CommandError(f"redis-cli PORT_TABLE pipeline: {len(lines)} lines, expected {want}")
    for line in lines:
        if _REDIS_ERROR.match(line):
            raise CommandError(f"redis-cli PORT_TABLE pipeline error: {line[:200]}")
    n = len(PORT_STATUS_FIELDS)
    return {
        p: dict(zip(PORT_STATUS_FIELDS, lines[i * n : (i + 1) * n], strict=True))
        for i, p in enumerate(ports)
    }


def read_port_status(transport: Transport, ports: Sequence[str]) -> dict[str, dict[str, str]]:
    """APPL_DB admin/oper status of every port with ONE exec (needs stdin support)."""
    if not ports:
        return {}
    res = transport.run(list(PORT_STATUS_ARGV), stdin=port_status_script(ports)).check()
    return parse_port_status_pipeline(res.stdout, ports)


def read_link_stats(transport: Transport, ports: Collection[str]) -> dict[str, IfCounters]:
    return parse_ip_link_stats(_out(transport, list(LINK_STATS_ARGV)), ports)


def read_route_table(transport: Transport) -> dict[str, SelectedRoute]:
    return parse_route_table(_out(transport, list(ROUTE_TABLE_ARGV)))


def _out(transport: Transport, argv: list[str]) -> str:
    return transport.run(argv).check().stdout


class DeadlineTransport:
    """Clamp every command's timeout to a per-device deadline (monotonic clock).

    Once the deadline has passed, further commands fail immediately with
    TransportError instead of starting, so one slow device cannot hold a
    polling cycle longer than its budget.
    """

    def __init__(self, inner: Transport, deadline: float, clock: Callable[[], float]) -> None:
        self._inner = inner
        self._deadline = deadline
        self._clock = clock

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise TransportError(
                f"{self._inner.identity.device}: per-device collection deadline exceeded"
            )
        return self._inner.run(argv, stdin=stdin, timeout=min(timeout, remaining))


# --------------------------------------------------------------------------- batched reads

SERVICES_ARGV = ("supervisorctl", "status")
PORT_STATUS_ARGV = ("redis-cli", "-n", "0")
LINK_STATS_ARGV = ("ip", "-j", "-s", "link")
BGP_SUMMARY_ARGV = ("vtysh", "-c", "show bgp ipv4 unicast summary json")
ROUTE_TABLE_ARGV = ("vtysh", "-c", "show ip route json")
CONFIG_DB_ARGV = ("sonic-cfggen", "-d", "--print-data")
FRR_RUNNING_ARGV = ("vtysh", "-c", "show running-config")


class BatchTransport(Protocol):
    def run_batch(
        self,
        commands: Sequence[Sequence[str]],
        *,
        stdin_index: int | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> list[CommandResult]: ...


def collection_commands(
    ports: Sequence[str], *, drift: bool
) -> tuple[list[tuple[str, ...]], str | None]:
    """The canonical read commands of one collection cycle (same as the collector runs),
    plus the stdin of the port-status pipeline (index 1)."""
    cmds = [SERVICES_ARGV, PORT_STATUS_ARGV, LINK_STATS_ARGV, BGP_SUMMARY_ARGV, ROUTE_TABLE_ARGV]
    if drift:
        cmds += [CONFIG_DB_ARGV, FRR_RUNNING_ARGV]
    return cmds, (port_status_script(ports) if ports else None)


def prefetch_reads(
    transport: BatchTransport, ports: Sequence[str], *, drift: bool, timeout: float
) -> dict[tuple[tuple[str, ...], str | None], CommandResult]:
    cmds, stdin = collection_commands(ports, drift=drift)
    results = transport.run_batch(cmds, stdin_index=1, stdin=stdin, timeout=timeout)
    out: dict[tuple[tuple[str, ...], str | None], CommandResult] = {}
    for i, (argv, res) in enumerate(zip(cmds, results, strict=True)):
        key = (argv, stdin if i == 1 else None)
        out[key] = CommandResult(argv, res.returncode, res.stdout, res.stderr, res.duration_s)
    return out


class PrefetchedTransport:
    """Answers commands from a prefetched batch (each result used once), else runs them."""

    def __init__(
        self,
        inner: Transport,
        results: dict[tuple[tuple[str, ...], str | None], CommandResult],
    ) -> None:
        self._inner = inner
        self._results = dict(results)
        self.served = 0

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        hit = self._results.pop((tuple(str(a) for a in argv), stdin), None)
        if hit is not None:
            self.served += 1
            return hit
        return self._inner.run(argv, stdin=stdin, timeout=timeout)
