"""Pure helpers: fabric links and the route expectations that follow from link failures.

Derived only from the generated model/expectations (intent), never from
observation, so a scenario knows in advance what "converged" must look like.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from netops360.domain.models import Role
from netops360.errors import ScenarioError
from netops360.lab.generated import GeneratedEnv


@dataclass(frozen=True)
class FabricLink:
    name: str  # e.g. "spine1-leaf1"
    leaf: str
    spine: str
    leaf_port: str
    spine_port: str
    leaf_ip: str  # leaf address on the link (the spine's BGP peer IP)
    spine_ip: str  # spine address on the link (the leaf's BGP peer IP / next hop)


def fabric_links(gen: GeneratedEnv) -> dict[tuple[str, str], FabricLink]:
    """{(leaf, spine): FabricLink} for every leaf-spine link."""
    out: dict[tuple[str, str], FabricLink] = {}
    for dev in gen.devices.values():
        if dev.role is not Role.LEAF:
            continue
        for i in dev.interfaces:
            if i.link_kind != "fabric":
                continue
            spine = gen.devices[i.peer_device]
            peer_if = next(
                p for p in spine.interfaces if p.link == i.link and p.peer_device == dev.name
            )
            out[(dev.name, spine.name)] = FabricLink(
                name=i.link,
                leaf=dev.name,
                spine=spine.name,
                leaf_port=i.port,
                spine_port=peer_if.port,
                leaf_ip=str(i.address.ip),
                spine_ip=str(peer_if.address.ip),
            )
    return out


def uplinks(gen: GeneratedEnv, leaf: str) -> list[FabricLink]:
    links = [lk for (lf, _), lk in sorted(fabric_links(gen).items()) if lf == leaf]
    if not links:
        raise ScenarioError(f"{leaf} has no fabric uplinks in environment {gen.env}")
    return links


def link(gen: GeneratedEnv, leaf: str, spine: str) -> FabricLink:
    try:
        return fabric_links(gen)[(leaf, spine)]
    except KeyError:
        raise ScenarioError(f"no fabric link between {leaf} and {spine} in {gen.env}") from None


def routes_with_links_down(
    gen: GeneratedEnv, down: set[tuple[str, str]]
) -> dict[str, list[dict[str, Any]]]:
    """Leaf route expectations when the given (leaf, spine) links are down.

    A path from leaf L via spine S survives iff L-S is up and, for a route
    originated by another leaf O, O-S is up too (spines share AS 65000, so a
    spine never re-learns another spine's paths: no detour exists). A route with
    no surviving path is expected ABSENT (``next_hops == []``).
    """
    links = fabric_links(gen)
    by_peer_ip = {(lk.leaf, lk.spine_ip): lk.spine for lk in links.values()}
    out: dict[str, list[dict[str, Any]]] = {}
    for leaf, routes in sorted(gen.expectations["routes"].items()):
        rows = []
        for r in routes:
            origin = r["origin_device"]
            origin_is_leaf = gen.devices[origin].role is Role.LEAF
            keep = []
            for nh in r["next_hops"]:
                spine = by_peer_ip[(leaf, nh)]
                if (leaf, spine) in down:
                    continue
                if origin_is_leaf and (origin, spine) in down:
                    continue
                keep.append(nh)
            rows.append({**r, "next_hops": sorted(keep), "ecmp_paths": len(keep)})
        out[leaf] = rows
    return out


def changed_routes(
    before: dict[str, list[dict[str, Any]]], after: dict[str, list[dict[str, Any]]]
) -> dict[str, list[str]]:
    """{leaf: [prefix, ...]} whose next-hop set differs between two expectation sets."""
    out: dict[str, list[str]] = {}
    for leaf, rows in after.items():
        old = {r["prefix"]: r["next_hops"] for r in before.get(leaf, [])}
        diff = [r["prefix"] for r in rows if old.get(r["prefix"]) != r["next_hops"]]
        if diff:
            out[leaf] = sorted(diff)
    return out


def host_behind(gen: GeneratedEnv, leaf: str) -> str:
    for d in gen.hosts():
        if any(i.link_kind == "host" and i.peer_device == leaf for i in d.interfaces):
            return d.name
    raise ScenarioError(f"no host attached to {leaf}")


def host_pairs_via(gen: GeneratedEnv, leaf: str) -> list[tuple[str, str]]:
    """Ordered host pairs whose traffic traverses ``leaf`` (its host <-> every other host)."""
    local = host_behind(gen, leaf)
    others = [d.name for d in gen.hosts() if d.name != local]
    return [(local, o) for o in others] + [(o, local) for o in others]


def all_host_pairs(gen: GeneratedEnv) -> list[tuple[str, str]]:
    hosts = [d.name for d in gen.hosts()]
    return [(a, b) for a in hosts for b in hosts if a != b]
