"""FRR-native BGP configuration renderer (``sonic/<device>/frr.conf``).

Ownership decision (Slice B, observed on docker-sonic-vs 202511 build 1290417):
the image ships no bgpcfgd and no frrcfgd, so CONFIG_DB BGP tables would be
inert. netops360 is therefore the single writer of FRR configuration on each
switch and applies this file through ``vtysh`` (see netops360.sonic.frr_apply).

The image runs ``frr defaults traditional``, where ``bgp ebgp-requires-policy``
is ON. Every neighbor therefore gets explicit route-maps in both directions;
the knob is never disabled. allowas-in / as-override are never rendered.

Output format mirrors FRR 10.4.1 ``show running-config`` so the file reads the
same as the device, but apply/verify compare parsed constructs, not bytes.
"""

from __future__ import annotations

from ipaddress import IPv4Network

from netops360.domain.derive import DeviceModel
from netops360.domain.models import Policy, PolicyIntent, PrefixEntry
from netops360.errors import GenerationError

# Explicit final entry of every route-map: the policy's default action.
FINAL_SEQ = 65535
MAXIMUM_PATHS = 8
PREFIX_LIST_SEQ_STEP = 10


def prefix_entry_spec(entry: PrefixEntry) -> str:
    """Canonical FRR spelling of a prefix-list match.

    exact -> ``P``; ``ge`` is emitted only when above the prefix length and
    ``le`` only when it adds information (FRR rejects ``ge`` <= prefix length).
    """
    plen = entry.prefix.prefixlen
    low, high = entry.length_range
    if (low, high) == (plen, plen):
        return str(entry.prefix)
    parts = [str(entry.prefix)]
    if low > plen:
        parts.append(f"ge {low}")
        if high < 32:
            parts.append(f"le {high}")
    else:
        parts.append(f"le {high}")
    return " ".join(parts)


def _policies_for(dev: DeviceModel, policies: PolicyIntent) -> list[Policy]:
    wanted = {s.import_policy for s in dev.bgp_sessions} | {
        s.export_policy for s in dev.bgp_sessions
    }
    by_name = {p.name: p for p in policies.policies}
    missing = sorted(wanted - set(by_name))
    if missing:
        raise GenerationError(f"{dev.name}: undefined policies {missing}")
    return [by_name[n] for n in sorted(wanted)]


def render_frr_lines(dev: DeviceModel, policies: PolicyIntent) -> list[str]:
    """The owned FRR constructs as configuration lines (no header)."""
    if dev.asn is None or dev.router_id is None:
        raise GenerationError(f"{dev.name}: FRR config is only rendered for switches")
    used = _policies_for(dev, policies)
    sets = {s.name: s for s in policies.prefix_sets}
    set_names = sorted({r.match_prefix_set for p in used for r in p.rules})

    lines: list[str] = []
    for name in set_names:
        pset = sets[name]
        for i, entry in enumerate(pset.entries, start=1):
            seq = i * PREFIX_LIST_SEQ_STEP
            lines.append(f"ip prefix-list {name} seq {seq} permit {prefix_entry_spec(entry)}")
    lines.append("!")

    for policy in used:
        for rule in policy.ordered_rules():
            if rule.seq >= FINAL_SEQ:
                raise GenerationError(
                    f"policy {policy.name}: seq {rule.seq} collides with the final entry"
                )
            lines += [
                f"route-map {policy.name} {rule.action} {rule.seq}",
                f" match ip address prefix-list {rule.match_prefix_set}",
                "exit",
                "!",
            ]
        lines += [f"route-map {policy.name} {policy.default_action} {FINAL_SEQ}", "exit", "!"]

    sessions = sorted(dev.bgp_sessions, key=lambda s: int(s.peer_ip))
    lines += [f"router bgp {dev.asn}", f" bgp router-id {dev.router_id}"]
    if dev.bgp_timers is not None:
        keepalive, hold = dev.bgp_timers
        lines.append(f" timers bgp {keepalive} {hold}")
    for s in sessions:
        lines += [
            f" neighbor {s.peer_ip} remote-as {s.peer_asn}",
            f" neighbor {s.peer_ip} description {s.peer_device}:{_peer_port(dev, s.local_port)}",
        ]
    lines += [" !", " address-family ipv4 unicast"]
    for prefix in sorted(dev.originated_prefixes, key=IPv4Network):
        lines.append(f"  network {prefix}")
    for s in sessions:
        lines += [
            f"  neighbor {s.peer_ip} route-map {s.import_policy} in",
            f"  neighbor {s.peer_ip} route-map {s.export_policy} out",
        ]
    lines += [f"  maximum-paths {MAXIMUM_PATHS}", " exit-address-family", "exit", "!"]
    return lines


def _peer_port(dev: DeviceModel, local_port: str) -> str:
    iface = next((i for i in dev.interfaces if i.port == local_port), None)
    if iface is None:
        raise GenerationError(f"{dev.name}: no interface for BGP local port {local_port}")
    return iface.peer_port


def render_frr(dev: DeviceModel, policies: PolicyIntent, header: str) -> bytes:
    body = "\n".join(render_frr_lines(dev, policies)) + "\n"
    return (header + body).encode("utf-8")
