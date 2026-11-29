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
    """redis-cli (non-tty) HGETALL output: alternating field/value lines.

    A trailing empty line is dropped only when it makes the count odd (empty reply
    for a missing key). An even count ending in "" is a real empty value: OBSERVED on
    sonic-vm, APPL_DB PORT_TABLE:<port> ends with ``description`` = "".
    """
    lines = text.splitlines()
    if len(lines) % 2 and lines[-1] == "":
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
class BgpNeighbor:
    """Per-neighbor session detail from ``show bgp neighbors json`` (FRR 10.4.1)."""

    peer_ip: str
    state: str
    remote_as: int
    hold_ms: int  # negotiated (bgpTimerHoldTimeMsecs)
    configured_hold_ms: int  # bgpTimerConfiguredHoldTimeMsecs
    keepalive_ms: int
    configured_keepalive_ms: int
    connections_established: int
    established_epoch: int  # bgpTimerUpEstablishedEpoch (0 when never established)

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


def parse_bgp_neighbors(text: str) -> dict[str, BgpNeighbor]:
    """``vtysh -c 'show bgp neighbors json'`` -> {peer_ip: BgpNeighbor}."""
    if text.lstrip().startswith("%"):
        return {}
    data = parse_json(text, "bgp neighbors")
    if not isinstance(data, dict):
        raise CommandError("bgp neighbors JSON is not an object")
    out: dict[str, BgpNeighbor] = {}
    for ip, n in data.items():
        if not isinstance(n, dict) or "bgpState" not in n:
            continue
        out[ip] = BgpNeighbor(
            peer_ip=ip,
            state=str(n.get("bgpState", "unknown")),
            remote_as=int(n.get("remoteAs", 0)),
            hold_ms=int(n.get("bgpTimerHoldTimeMsecs", 0)),
            configured_hold_ms=int(n.get("bgpTimerConfiguredHoldTimeMsecs", 0)),
            keepalive_ms=int(n.get("bgpTimerKeepAliveIntervalMsecs", 0)),
            configured_keepalive_ms=int(n.get("bgpTimerConfiguredKeepAliveIntervalMsecs", 0)),
            connections_established=int(n.get("connectionsEstablished", 0)),
            established_epoch=int(n.get("bgpTimerUpEstablishedEpoch", 0)),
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


# --------------------------------------------------------------------------- ASIC_DB ECMP
# Object/attribute names OBSERVED in ASIC_DB (redis db 1) on docker-sonic-vs 202511
# build 1290417 (fixtures asic_db_*.full.*): a route entry's NEXT_HOP_ID points at a
# NEXT_HOP_GROUP (ECMP), a NEXT_HOP (single path), or something else (router
# interface for connected subnets, CPU port for local addresses).

ASIC_ROUTE_PREFIX = "ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:"
ASIC_NH_PREFIX = "ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP:"
ASIC_NHG_PREFIX = "ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP_GROUP:"
ASIC_NHGM_PREFIX = "ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP_GROUP_MEMBER:"
ROUTE_NEXT_HOP_ID = "SAI_ROUTE_ENTRY_ATTR_NEXT_HOP_ID"
NH_IP = "SAI_NEXT_HOP_ATTR_IP"
NHG_TYPE = "SAI_NEXT_HOP_GROUP_ATTR_TYPE"
NHGM_GROUP_ID = "SAI_NEXT_HOP_GROUP_MEMBER_ATTR_NEXT_HOP_GROUP_ID"
NHGM_NH_ID = "SAI_NEXT_HOP_GROUP_MEMBER_ATTR_NEXT_HOP_ID"


@dataclass(frozen=True)
class AsicRoute:
    """How ASIC_DB programs one route (SAI objects only: no hashing/line-rate meaning)."""

    prefix: str
    kind: str  # "next_hop_group" | "next_hop" | "other" | "absent"
    target_oid: str  # value of SAI_ROUTE_ENTRY_ATTR_NEXT_HOP_ID ("" if absent/unset)
    group_type: str  # SAI_NEXT_HOP_GROUP_ATTR_TYPE ("" unless next_hop_group)
    member_count: int  # NEXT_HOP_GROUP_MEMBER objects referencing the group (1 for next_hop)
    next_hops: tuple[str, ...]  # sorted SAI_NEXT_HOP_ATTR_IP values

    def as_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "kind": self.kind,
            "target_oid": self.target_oid,
            "group_type": self.group_type,
            "member_count": self.member_count,
            "next_hops": list(self.next_hops),
        }


def asic_route_key_index(keys: list[str]) -> dict[str, str]:
    """{dest prefix: full ROUTE_ENTRY key} from ``KEYS <ASIC_ROUTE_PREFIX>*``."""
    out: dict[str, str] = {}
    for key in keys:
        if not key.startswith(ASIC_ROUTE_PREFIX):
            continue
        try:
            dest = json.loads(key[len(ASIC_ROUTE_PREFIX) :]).get("dest")
        except json.JSONDecodeError:
            continue
        if dest:
            out[str(dest)] = key
    return out


def resolve_asic_route(
    prefix: str, route_fields: dict[str, str] | None, objects: dict[str, dict[str, str]]
) -> AsicRoute:
    """Follow a route entry's NEXT_HOP_ID through ``objects`` (NEXT_HOP* keys -> fields)."""
    if route_fields is None:
        return AsicRoute(prefix, "absent", "", "", 0, ())
    oid = route_fields.get(ROUTE_NEXT_HOP_ID, "")
    nh = objects.get(f"{ASIC_NH_PREFIX}{oid}")
    if nh is not None:
        return AsicRoute(prefix, "next_hop", oid, "", 1, (nh.get(NH_IP, ""),))
    group = objects.get(f"{ASIC_NHG_PREFIX}{oid}")
    if group is None:
        return AsicRoute(prefix, "other", oid, "", 0, ())
    members = [
        f
        for k, f in objects.items()
        if k.startswith(ASIC_NHGM_PREFIX) and f.get(NHGM_GROUP_ID) == oid
    ]
    ips = []
    for m in members:
        member_nh = objects.get(f"{ASIC_NH_PREFIX}{m.get(NHGM_NH_ID, '')}")
        ips.append(member_nh.get(NH_IP, "") if member_nh is not None else "UNRESOLVED")
    return AsicRoute(
        prefix, "next_hop_group", oid, group.get(NHG_TYPE, ""), len(members), tuple(sorted(ips))
    )


_PING_SEQ_RE = re.compile(r"^\d+ bytes from \S+: seq=(\d+) ", re.MULTILINE)


def parse_ping_seqs(text: str) -> frozenset[int]:
    """busybox ping reply lines (``64 bytes from X: seq=N ttl=..``) -> answered seq numbers."""
    return frozenset(int(m.group(1)) for m in _PING_SEQ_RE.finditer(text))


def parse_route_get(text: str) -> tuple[str, str]:
    """iproute2 ``ip -j route get D from S iif I`` -> (gateway or "", dev): the kernel's
    per-flow choice among ECMP next hops (read-only lookup, no packet sent)."""
    data = parse_json(text, "ip route get")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise CommandError("ip route get: unexpected JSON shape")
    return str(data[0].get("gateway", "")), str(data[0].get("dev", ""))
