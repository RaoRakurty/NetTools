"""Pure parsers for outputs observed on docker-sonic-vs 202511 build 1290417.

Every parser here has a contract test against captured real output
(tests/fixtures/contract/sonic-vs-202511-1290417/). JSON sources are preferred;
the few text formats (supervisorctl, redis-cli, lanemap.ini, busybox ip) are
parsed strictly and reject anything unexpected.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network
from typing import Any

import yaml

from netops360.errors import CommandError


@dataclass(frozen=True)
class SonicVersion:
    branch: str
    build_number: int
    commit_id: str
    asic_type: str
    sonic_os_version: str
    build_date: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "build_number": self.build_number,
            "commit_id": self.commit_id,
            "asic_type": self.asic_type,
            "sonic_os_version": self.sonic_os_version,
            "build_date": self.build_date,
        }


def parse_sonic_version(text: str) -> SonicVersion:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise CommandError("sonic_version.yml is not a mapping")
    try:
        return SonicVersion(
            branch=str(data["branch"]),
            build_number=int(data["build_number"]),
            commit_id=str(data["commit_id"]),
            asic_type=str(data["asic_type"]),
            sonic_os_version=str(data.get("sonic_os_version", "")),
            build_date=str(data.get("build_date", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CommandError(f"sonic_version.yml lacks required fields: {exc}") from None


_SUP_RE = re.compile(r"^(\S+)\s+([A-Z]+)\s*(.*)$")
SUP_STATES = frozenset(
    {"STOPPED", "STARTING", "RUNNING", "BACKOFF", "STOPPING", "EXITED", "FATAL", "UNKNOWN"}
)


def parse_supervisorctl_status(text: str) -> dict[str, str]:
    """``supervisorctl status`` -> {program: STATE}."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _SUP_RE.match(line)
        if m is None or m.group(2) not in SUP_STATES:
            raise CommandError(f"unexpected supervisorctl line: {line!r}")
        out[m.group(1)] = m.group(2)
    return out


def parse_redis_hgetall(text: str) -> dict[str, str]:
    """redis-cli (non-tty) HGETALL output: alternating field/value lines."""
    lines = text.splitlines()
    if lines and lines[-1] == "":
        lines = lines[:-1]
    if len(lines) % 2:
        raise CommandError(f"odd number of lines in HGETALL output ({len(lines)})")
    return dict(zip(lines[0::2], lines[1::2], strict=True))


def parse_redis_keys(text: str) -> list[str]:
    return sorted(line for line in text.splitlines() if line.strip())


def parse_lanemap(text: str) -> dict[str, tuple[int, ...]]:
    """``/usr/share/sonic/hwsku/lanemap.ini``: ``ethN:l1,l2,...`` per line."""
    out: dict[str, tuple[int, ...]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        iface, sep, lanes = line.partition(":")
        if not sep or not re.fullmatch(r"eth[1-9][0-9]*", iface):
            raise CommandError(f"unexpected lanemap line: {line!r}")
        out[iface] = tuple(int(x) for x in lanes.split(","))
    return out


def map_clab_to_sonic(
    lanemap: dict[str, tuple[int, ...]], config_db: dict[str, Any]
) -> dict[str, str]:
    """Join lanemap (ethN -> lanes) with CONFIG_DB PORT lanes -> {ethN: EthernetX}."""
    by_lanes: dict[tuple[int, ...], str] = {}
    for port, fields in config_db.get("PORT", {}).items():
        lanes = fields.get("lanes")
        if lanes:
            by_lanes[tuple(int(x) for x in str(lanes).split(","))] = port
    return {iface: by_lanes.get(lanes, "UNMAPPED") for iface, lanes in sorted(lanemap.items())}


def parse_json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CommandError(f"{what}: invalid JSON ({exc.msg} at {exc.pos})") from None


@dataclass(frozen=True)
class BgpPeer:
    peer_ip: str
    remote_as: int
    local_as: int
    state: str
    pfx_rcd: int
    pfx_snt: int
    description: str


def parse_bgp_summary(text: str) -> dict[str, BgpPeer]:
    """``vtysh -c 'show bgp ipv4 unicast summary json'`` -> {peer_ip: BgpPeer}.

    No BGP instance prints ``{}`` (or a ``% BGP instance not found`` line):
    both yield an empty mapping.
    """
    if text.lstrip().startswith("%"):
        return {}
    data = parse_json(text, "bgp summary")
    if not isinstance(data, dict):
        raise CommandError("bgp summary JSON is not an object")
    peers = data.get("peers", {})
    out: dict[str, BgpPeer] = {}
    for ip, p in peers.items():
        out[ip] = BgpPeer(
            peer_ip=ip,
            remote_as=int(p.get("remoteAs", 0)),
            local_as=int(p.get("localAs", data.get("as", 0))),
            state=str(p.get("state", "unknown")),
            pfx_rcd=int(p.get("pfxRcd", 0)),
            pfx_snt=int(p.get("pfxSnt", 0)),
            description=str(p.get("desc", "")),
        )
    return out


@dataclass(frozen=True)
class RouteView:
    prefix: str
    protocol: str
    next_hops: tuple[str, ...]  # sorted gateway IPs ("" for connected)
    interfaces: tuple[str, ...]  # sorted


def parse_frr_route(text: str, prefix: str) -> RouteView | None:
    """``vtysh -c 'show ip route <p> json'``: the selected entry, or None."""
    data = parse_json(text, "frr route")
    entries = data.get(prefix, []) if isinstance(data, dict) else []
    for e in entries:
        if e.get("selected"):
            nhs = [n for n in e.get("nexthops", []) if n.get("active", False)]
            return RouteView(
                prefix=prefix,
                protocol=str(e.get("protocol", "")),
                next_hops=tuple(sorted(str(n.get("ip", "")) for n in nhs)),
                interfaces=tuple(sorted(str(n.get("interfaceName", "")) for n in nhs)),
            )
    return None


def parse_kernel_route(text: str, prefix: str) -> RouteView | None:
    """``ip -j route show <p>`` (iproute2 JSON) for one prefix."""
    data = parse_json(text, "kernel route") if text.strip() else []
    want = IPv4Network(prefix)
    for e in data:
        dst = e.get("dst", "")
        dst_net = IPv4Network(dst if "/" in dst else f"{dst}/32") if dst != "default" else None
        if dst_net != want:
            continue
        if "nexthops" in e:
            hops = [(str(n.get("gateway", "")), str(n.get("dev", ""))) for n in e["nexthops"]]
        else:
            hops = [(str(e.get("gateway", "")), str(e.get("dev", "")))]
        return RouteView(
            prefix=prefix,
            protocol=str(e.get("protocol", "")),
            next_hops=tuple(sorted(h[0] for h in hops)),
            interfaces=tuple(sorted(h[1] for h in hops)),
        )
    return None


def appl_db_route_key(prefix: str) -> str:
    """APPL_DB ROUTE_TABLE key: host routes drop the ``/32`` (observed)."""
    net = IPv4Network(prefix)
    return f"ROUTE_TABLE:{net.network_address}" if net.prefixlen == 32 else f"ROUTE_TABLE:{net}"


def parse_appl_db_route(fields: dict[str, str], prefix: str) -> RouteView | None:
    if not fields:
        return None
    hops = [h for h in fields.get("nexthop", "").split(",") if h]
    ifs = [i for i in fields.get("ifname", "").split(",") if i]
    return RouteView(
        prefix=prefix,
        protocol=fields.get("protocol", ""),
        next_hops=tuple(sorted(hops)),
        interfaces=tuple(sorted(ifs)),
    )


def asic_route_prefixes(keys: list[str]) -> set[str]:
    """Destination prefixes from ASIC_DB ``ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:{json}`` keys."""
    out: set[str] = set()
    marker = "SAI_OBJECT_TYPE_ROUTE_ENTRY:"
    for key in keys:
        _, _, blob = key.partition(marker)
        if not blob:
            continue
        try:
            dest = json.loads(blob).get("dest")
        except json.JSONDecodeError:
            continue
        if dest:
            out.add(str(dest))
    return out


@dataclass(frozen=True)
class InterfaceAddr:
    ifname: str
    address: IPv4Interface
    flags: tuple[str, ...]


def parse_ip_j_addr(text: str) -> list[InterfaceAddr]:
    """iproute2 ``ip -j addr`` -> IPv4 addresses (SONiC side)."""
    out: list[InterfaceAddr] = []
    for link in parse_json(text, "ip -j addr"):
        for a in link.get("addr_info", []):
            if a.get("family") == "inet":
                out.append(
                    InterfaceAddr(
                        str(link["ifname"]),
                        IPv4Interface(f"{a['local']}/{a['prefixlen']}"),
                        tuple(link.get("flags", [])),
                    )
                )
    return out


_BB_ADDR_RE = re.compile(r"^\d+:\s+(\S+?)(?:@\S+)?\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)\b")


def parse_busybox_ip_o_addr(text: str) -> list[tuple[str, IPv4Interface]]:
    """busybox ``ip -o -4 addr`` (alpine hosts have no ``ip -j``)."""
    out: list[tuple[str, IPv4Interface]] = []
    for line in text.splitlines():
        m = _BB_ADDR_RE.match(line.strip())
        if m:
            out.append((m.group(1), IPv4Interface(m.group(2))))
    return out


@dataclass(frozen=True)
class HostRoute:
    dst: str  # "default" or prefix
    via: str | None
    dev: str


_BB_ROUTE_RE = re.compile(r"^(\S+)(?:\s+via\s+(\S+))?\s+dev\s+(\S+)")


def parse_busybox_ip_route(text: str) -> list[HostRoute]:
    """busybox ``ip -4 route`` lines, e.g. ``default via 192.168.10.1 dev eth1``."""
    out: list[HostRoute] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _BB_ROUTE_RE.match(line)
        if m is None:
            raise CommandError(f"unexpected route line: {line!r}")
        out.append(HostRoute(m.group(1), m.group(2), m.group(3)))
    return out


_PING_RE = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")


def parse_ping(text: str) -> tuple[int, int]:
    """(transmitted, received) from busybox/iputils ping summary; (0, 0) if absent."""
    m = _PING_RE.search(text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def parse_sha256sum(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            out[parts[1]] = parts[0]
    return out
