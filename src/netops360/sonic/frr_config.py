"""Parse and diff the FRR constructs netops360 owns (no frr-reload.py on the image).

Owned constructs (single writer, ADR on BGP ownership):
  * every ``ip prefix-list`` entry
  * every ``route-map`` entry
  * every zebra ``ip protocol <proto> route-map <name>`` line: it references an owned
    route-map, and zebra treats a reference to a missing route-map as deny (OBSERVED
    on sonic-vm: bgpcfgd's ``ip protocol bgp route-map RM_SET_SRC`` left every BGP
    route "inactive" once the factory RM_SET_SRC route-map was removed)
  * the default-VRF ``router bgp`` instance (global lines and address-family blocks)

Everything else in ``show running-config`` (frr version, hostname, zebra/fpm
lines, nht, interfaces, ...) is ignored and never touched.

The parser understands the layout FRR 10.4.1 prints (``exit`` /
``exit-address-family`` terminators, one-space body indentation), captured as
contract fixtures under tests/fixtures/contract/. Anything inside an owned
construct that we cannot model (e.g. a VRF BGP instance) is reported in
``unsupported`` and the differ refuses to proceed (fail closed).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

IPV4_UNICAST = "ipv4 unicast"

_PL_RE = re.compile(r"^ip prefix-list (\S+) seq (\d+) (permit|deny) (.+)$")
_RM_RE = re.compile(r"^route-map (\S+) (permit|deny) (\d+)$")
_BGP_RE = re.compile(r"^router bgp (\d+)$")
_NEIGHBOR_RE = re.compile(r"^neighbor (\S+) ")
_REMOTE_AS_RE = re.compile(r"^neighbor (\S+) remote-as (\S+)$")
_IP_PROTOCOL_RE = re.compile(r"^ip protocol (\S+) route-map (\S+)$")


@dataclass(frozen=True)
class RouteMapEntry:
    name: str
    action: str
    seq: int
    body: tuple[str, ...]

    @property
    def header(self) -> str:
        return f"route-map {self.name} {self.action} {self.seq}"


@dataclass(frozen=True)
class BgpInstance:
    asn: int
    global_lines: tuple[str, ...]  # stripped, in file order
    address_families: dict[str, tuple[str, ...]]  # af name -> stripped lines

    def global_set(self) -> frozenset[str]:
        return frozenset(self.global_lines)

    def af_set(self, af: str) -> frozenset[str]:
        return frozenset(self.address_families.get(af, ()))

    def neighbors(self) -> set[str]:
        found = {m.group(1) for line in self.global_lines if (m := _NEIGHBOR_RE.match(line))}
        for lines in self.address_families.values():
            found |= {m.group(1) for line in lines if (m := _NEIGHBOR_RE.match(line))}
        return found

    def remote_as(self, neighbor: str) -> str | None:
        for line in self.global_lines:
            m = _REMOTE_AS_RE.match(line)
            if m and m.group(1) == neighbor:
                return m.group(2)
        return None


@dataclass(frozen=True)
class FrrOwnedConfig:
    prefix_lists: dict[tuple[str, int], str] = field(default_factory=dict)  # -> full line
    route_maps: dict[tuple[str, int], RouteMapEntry] = field(default_factory=dict)
    bgp: BgpInstance | None = None
    unsupported: tuple[str, ...] = ()
    ip_protocols: dict[str, str] = field(default_factory=dict)  # protocol -> full line

    def summary(self) -> dict[str, int]:
        return {
            "prefix_list_entries": len(self.prefix_lists),
            "route_map_entries": len(self.route_maps),
            "bgp_neighbors": len(self.bgp.neighbors()) if self.bgp else 0,
        }


class FrrParseError(ValueError):
    """Running configuration contains owned constructs we cannot model."""


def parse_frr_config(text: str) -> FrrOwnedConfig:
    """Extract owned constructs from FRR configuration text (running or candidate)."""
    prefix_lists: dict[tuple[str, int], str] = {}
    route_maps: dict[tuple[str, int], RouteMapEntry] = {}
    ip_protocols: dict[str, str] = {}
    bgp: BgpInstance | None = None
    unsupported: list[str] = []

    # state: None | "route-map" | "bgp" | "bgp-af" | "other"
    state: str | None = None
    rm_head: tuple[str, str, int] | None = None
    rm_body: list[str] = []
    bgp_asn: int | None = None
    bgp_global: list[str] = []
    bgp_afs: dict[str, list[str]] = {}
    current_af: str | None = None

    def close_route_map() -> None:
        nonlocal rm_head, rm_body
        if rm_head is not None:
            name, action, seq = rm_head
            route_maps[(name, seq)] = RouteMapEntry(name, action, seq, tuple(rm_body))
        rm_head, rm_body = None, []

    def close_bgp() -> None:
        nonlocal bgp, bgp_asn, bgp_global, bgp_afs, current_af
        if bgp_asn is not None:
            if bgp is not None:
                unsupported.append(f"second router bgp instance {bgp_asn}")
            else:
                bgp = BgpInstance(
                    bgp_asn, tuple(bgp_global), {k: tuple(v) for k, v in bgp_afs.items()}
                )
        bgp_asn, bgp_global, bgp_afs, current_af = None, [], {}, None

    def close_block() -> None:
        nonlocal state
        if state == "route-map":
            close_route_map()
        elif state in ("bgp", "bgp-af"):
            close_bgp()
        state = None

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("!"):
            continue
        indented = line[0] == " "
        if not indented:
            if stripped in ("exit", "end"):
                close_block()
                continue
            close_block()
            if m := _PL_RE.match(stripped):
                prefix_lists[(m.group(1), int(m.group(2)))] = stripped
            elif stripped.startswith("ip prefix-list "):
                unsupported.append(stripped)
            elif m := _IP_PROTOCOL_RE.match(stripped):
                ip_protocols[m.group(1)] = stripped
            elif m := _RM_RE.match(stripped):
                state = "route-map"
                rm_head = (m.group(1), m.group(2), int(m.group(3)))
            elif stripped.startswith("route-map "):
                unsupported.append(stripped)
                state = "other"
            elif m := _BGP_RE.match(stripped):
                state = "bgp"
                bgp_asn = int(m.group(1))
            elif stripped.startswith("router bgp"):
                unsupported.append(stripped)  # e.g. VRF instances
                state = "other"
            else:
                state = "other"
            continue
        # indented body line
        if state == "route-map":
            rm_body.append(stripped)
        elif state == "bgp":
            if stripped.startswith("address-family "):
                current_af = stripped.removeprefix("address-family ").strip()
                bgp_afs.setdefault(current_af, [])
                state = "bgp-af"
            else:
                bgp_global.append(stripped)
        elif state == "bgp-af":
            if stripped == "exit-address-family":
                state = "bgp"
                current_af = None
            else:
                assert current_af is not None  # noqa: S101 (state invariant)
                bgp_afs[current_af].append(stripped)
        # state "other"/None: not owned, ignore
    close_block()
    return FrrOwnedConfig(prefix_lists, route_maps, bgp, tuple(unsupported), ip_protocols)


# --------------------------------------------------------------------------- delta


def _route_map_block(entry: RouteMapEntry) -> list[str]:
    return [entry.header, *(f" {b}" for b in entry.body), "exit"]


def _bgp_full_block(bgp: BgpInstance) -> list[str]:
    out = [f"router bgp {bgp.asn}", *(f" {g}" for g in bgp.global_lines)]
    for af, lines in bgp.address_families.items():
        out += [f" address-family {af}", *(f"  {x}" for x in lines), " exit-address-family"]
    out.append("exit")
    return out


def _neighbor_of(line: str) -> str | None:
    m = _NEIGHBOR_RE.match(line)
    return m.group(1) if m else None


def _bgp_delta(running: BgpInstance, cand: BgpInstance) -> list[str]:
    """Delta inside one ``router bgp`` instance with the same ASN."""
    cand_neighbors = cand.neighbors()
    # Neighbors removed, or whose remote-as changes, are deleted wholesale and
    # (if still wanted) re-added with all their candidate lines.
    reset = {
        n
        for n in running.neighbors()
        if n not in cand_neighbors or running.remote_as(n) != cand.remote_as(n)
    }
    body: list[str] = [f" no neighbor {n}" for n in sorted(reset)]

    run_g, cand_g = running.global_set(), cand.global_set()
    for line in running.global_lines:
        if line not in cand_g and _neighbor_of(line) not in reset:
            body.append(f" no {line}")
    for line in cand.global_lines:
        if line not in run_g or _neighbor_of(line) in reset:
            body.append(f" {line}")

    afs = list(cand.address_families) + [
        af for af in running.address_families if af not in cand.address_families
    ]
    for af in afs:
        run_a, cand_a = running.af_set(af), cand.af_set(af)
        af_lines: list[str] = []
        for line in running.address_families.get(af, ()):
            if line not in cand_a and _neighbor_of(line) not in reset:
                af_lines.append(f"  no {line}")
        for line in cand.address_families.get(af, ()):
            if line not in run_a or _neighbor_of(line) in reset:
                af_lines.append(f"  {line}")
        if af_lines:
            body += [f" address-family {af}", *af_lines, " exit-address-family"]
    if not body:
        return []
    return [f"router bgp {cand.asn}", *body, "exit"]


def compute_delta(running: FrrOwnedConfig, candidate: FrrOwnedConfig) -> list[str]:
    """vtysh configuration lines that turn ``running`` into ``candidate``.

    Empty list means the owned constructs already match (no-op). Order:
    additions/changes of prefix-lists and route-maps, then zebra ``ip protocol``
    references, then BGP, then removal of ``ip protocol`` references, route-maps
    and prefix-lists no longer wanted (so references never dangle).
    """
    for cfg, label in ((running, "running"), (candidate, "candidate")):
        if cfg.unsupported:
            raise FrrParseError(
                f"{label} config has unsupported owned constructs: {cfg.unsupported}"
            )

    out: list[str] = []
    for key, line in sorted(candidate.prefix_lists.items()):
        have = running.prefix_lists.get(key)
        if have != line:
            if have is not None:
                out.append(f"no {have}")
            out.append(line)
    for key, entry in sorted(candidate.route_maps.items()):
        have_rm = running.route_maps.get(key)
        if have_rm != entry:
            if have_rm is not None:
                out.append(f"no {have_rm.header}")
            out += _route_map_block(entry)

    for proto, line in sorted(candidate.ip_protocols.items()):
        if running.ip_protocols.get(proto) != line:
            out.append(line)

    rb, cb = running.bgp, candidate.bgp
    if cb is not None and (rb is None or rb.asn != cb.asn):
        if rb is not None:
            out.append(f"no router bgp {rb.asn}")
        out += _bgp_full_block(cb)
    elif cb is not None and rb is not None:
        out += _bgp_delta(rb, cb)
    elif cb is None and rb is not None:
        out.append(f"no router bgp {rb.asn}")

    for proto, line in sorted(running.ip_protocols.items()):
        if proto not in candidate.ip_protocols:
            out.append(f"no {line}")
    for key, rm in sorted(running.route_maps.items()):
        if key not in candidate.route_maps:
            out.append(f"no {rm.header}")
    for key, line in sorted(running.prefix_lists.items()):
        if key not in candidate.prefix_lists:
            out.append(f"no {line}")
    return out


def owned_equal(running: FrrOwnedConfig, candidate: FrrOwnedConfig) -> bool:
    return not compute_delta(running, candidate)
