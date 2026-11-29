"""Cross-object intent validation.

Every check appends :class:`Violation` records instead of raising, so a single
run reports everything that is wrong. Codes are stable identifiers.

Global checks look at the whole fabric; environment checks look at the subset
an environment selects (topology closure and completeness, derived BGP
sessions, telemetry coverage).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from ipaddress import IPv4Address, IPv4Network
from itertools import combinations

from netops360.domain.derive import (
    derive_sessions,
    effective_platform_kind,
    endpoint_ips,
    environment_links,
    fabric_link_ips,
    link_kind,
    session_symmetry_problems,
)
from netops360.domain.models import GNMI_CAPABLE_KINDS, Device, IntentBundle, Link, Role
from netops360.domain.policy import evaluate, may_permit_within
from netops360.domain.ports import sonic_port_index, validate_host_port
from netops360.errors import PortNameError, Violation

DEFAULT_ROUTE = IPv4Network("0.0.0.0/0")

# Stable violation codes (also used by the schema layer for field errors).
DUPLICATE_NAME = "DUPLICATE_NAME"
DUPLICATE_IP = "DUPLICATE_IP"
DUPLICATE_LINK = "DUPLICATE_LINK"
DUPLICATE_PORT = "DUPLICATE_PORT"
SUBNET_OVERLAP = "SUBNET_OVERLAP"
INVALID_PREFIX = "INVALID_PREFIX"
INVALID_ADDRESS = "INVALID_ADDRESS"
ASN_COLLISION = "ASN_COLLISION"
SPINE_ASN_MISMATCH = "SPINE_ASN_MISMATCH"
INVALID_PORT = "INVALID_PORT"
ROLE_VIOLATION = "ROLE_VIOLATION"
UNKNOWN_REFERENCE = "UNKNOWN_REFERENCE"
GATEWAY_MISMATCH = "GATEWAY_MISMATCH"
MGMT_PREFIX_PERMITTED = "MGMT_PREFIX_PERMITTED"
DEFAULT_ROUTE_PERMITTED = "DEFAULT_ROUTE_PERMITTED"
INTENDED_PREFIX_DENIED = "INTENDED_PREFIX_DENIED"
POLICY_DIRECTION_MISMATCH = "POLICY_DIRECTION_MISMATCH"
TOPOLOGY_MISSING_LINK = "TOPOLOGY_MISSING_LINK"
TOPOLOGY_HOST_LINKS = "TOPOLOGY_HOST_LINKS"
TOPOLOGY_INCOMPLETE = "TOPOLOGY_INCOMPLETE"
BGP_NEIGHBOR_MISMATCH = "BGP_NEIGHBOR_MISMATCH"
TELEMETRY_TARGET_UNKNOWN = "TELEMETRY_TARGET_UNKNOWN"
TELEMETRY_TARGET_INVALID = "TELEMETRY_TARGET_INVALID"
TELEMETRY_TARGET_MISSING = "TELEMETRY_TARGET_MISSING"
PLATFORM_OVERRIDE_INVALID = "PLATFORM_OVERRIDE_INVALID"
PLATFORM_IMAGE_MISSING = "PLATFORM_IMAGE_MISSING"
GNMI_TARGET_UNSUPPORTED = "GNMI_TARGET_UNSUPPORTED"


def _dupes(names: Iterable[str]) -> list[str]:
    return sorted(name for name, count in Counter(names).items() if count > 1)


def _link_loc(index: int, link: Link) -> str:
    return f"fabric.yml: links[{index}] ({link.name})"


# --------------------------------------------------------------------------- global


def check_global(bundle: IntentBundle) -> list[Violation]:
    out: list[Violation] = []
    out += _check_names(bundle)
    devices = {d.name: d for d in bundle.fabric.devices}
    out += _check_links(bundle, devices)
    out += _check_addresses(bundle, devices)
    out += _check_overlaps(bundle)
    out += _check_asns(bundle)
    out += _check_gateways(bundle, devices)
    out += _check_policies(bundle, devices)
    out += _check_telemetry_targets(bundle, devices)
    out += _check_gnmi(bundle, devices)
    return out


def _check_names(bundle: IntentBundle) -> list[Violation]:
    out: list[Violation] = []
    groups = {
        "fabric.yml: devices": [d.name for d in bundle.fabric.devices],
        "policies.yml: prefix_sets": [p.name for p in bundle.policies.prefix_sets],
        "policies.yml: policies": [p.name for p in bundle.policies.policies],
        "telemetry.yml: polling.targets": list(bundle.telemetry.polling.targets),
    }
    for loc, names in groups.items():
        out += [
            Violation(DUPLICATE_NAME, loc, f"name {n!r} is defined more than once")
            for n in _dupes(names)
        ]
    for policy in bundle.policies.policies:
        for seq in _dupes(str(r.seq) for r in policy.rules):
            out.append(
                Violation(
                    DUPLICATE_NAME,
                    f"policies.yml: policies.{policy.name}",
                    f"rule seq {seq} is used more than once",
                )
            )
    return out


def _check_links(bundle: IntentBundle, devices: Mapping[str, Device]) -> list[Violation]:
    out: list[Violation] = []
    ports_used: dict[tuple[str, str], list[str]] = defaultdict(list)
    pair_count: Counter[frozenset[str]] = Counter()

    for i, link in enumerate(bundle.fabric.links):
        loc = _link_loc(i, link)
        missing = [ep.device for ep in (link.a, link.z) if ep.device not in devices]
        for name in missing:
            out.append(Violation(UNKNOWN_REFERENCE, loc, f"device {name!r} is not defined"))
        if missing:
            continue
        a, z = devices[link.a.device], devices[link.z.device]
        pair_count[frozenset((a.name, z.name))] += 1
        for ep in (link.a, link.z):
            ports_used[(ep.device, ep.port)].append(link.name)

        # interface naming per device role
        for ep, dev in ((link.a, a), (link.z, z)):
            try:
                if dev.role.is_switch:
                    sonic_port_index(ep.port)
                else:
                    validate_host_port(ep.port)
            except PortNameError as exc:
                out.append(Violation(INVALID_PORT, f"{loc} {ep.device}", str(exc)))

        if a.name == z.name:
            out.append(Violation(ROLE_VIOLATION, loc, "link connects a device to itself"))
            continue
        kind = link_kind(devices, link)
        if kind is None:
            out.append(Violation(ROLE_VIOLATION, loc, _role_problem(a, z)))
            continue

        if kind == "fabric":
            if link.prefix.prefixlen != 31:
                out.append(
                    Violation(INVALID_PREFIX, loc, f"fabric links require a /31, got {link.prefix}")
                )
                continue
            even, odd = fabric_link_ips(link.prefix)
            for ep, want, side in ((link.a, even, "spine"), (link.z, odd, "leaf")):
                if ep.ip is not None and ep.ip != want:
                    out.append(
                        Violation(
                            INVALID_ADDRESS,
                            f"{loc} {ep.device}",
                            f"{side} side of {link.prefix} must be {want}, got {ep.ip}",
                        )
                    )
        else:
            if link.prefix.prefixlen > 30:
                out.append(
                    Violation(
                        INVALID_PREFIX,
                        loc,
                        f"host links require a /30 or shorter, got {link.prefix}",
                    )
                )
            for ep in (link.a, link.z):
                if ep.ip is None:
                    out.append(
                        Violation(
                            INVALID_ADDRESS,
                            f"{loc} {ep.device}",
                            "host-facing endpoints require an explicit 'ip'",
                        )
                    )
                elif not _usable_in(ep.ip, link.prefix):
                    out.append(
                        Violation(
                            INVALID_ADDRESS,
                            f"{loc} {ep.device}",
                            f"{ep.ip} is not a usable host address in {link.prefix}",
                        )
                    )

    for (device, port), link_names in sorted(ports_used.items()):
        if len(link_names) > 1:
            out.append(
                Violation(
                    DUPLICATE_PORT,
                    f"fabric.yml: {device} {port}",
                    f"port used by several links: {', '.join(link_names)}",
                )
            )
    for pair, count in sorted(pair_count.items(), key=lambda kv: sorted(kv[0])):
        if count > 1:
            out.append(
                Violation(
                    DUPLICATE_LINK,
                    "fabric.yml: links",
                    f"{' and '.join(sorted(pair))} are linked {count} times; "
                    "exactly one link per device pair is intended",
                )
            )
    return out


def _role_problem(a: Device, z: Device) -> str:
    roles = (a.role, z.role)
    if roles == (Role.LEAF, Role.SPINE):
        return "fabric links must be declared with the spine on the a-side"
    if roles == (Role.HOST, Role.LEAF):
        return "host links must be declared with the leaf on the a-side"
    return f"{a.role.value}-{z.role.value} links are not allowed (only spine-leaf and leaf-host)"


def _usable_in(ip: IPv4Address, prefix: IPv4Network) -> bool:
    if ip not in prefix:
        return False
    if prefix.prefixlen >= 31:  # RFC 3021: both /31 addresses are usable
        return True
    return ip not in (prefix.network_address, prefix.broadcast_address)


def _check_addresses(bundle: IntentBundle, devices: Mapping[str, Device]) -> list[Violation]:
    out: list[Violation] = []
    mgmt = bundle.fabric.management.subnet
    owners: dict[IPv4Address, list[str]] = defaultdict(list)
    for dev in bundle.fabric.devices:
        owners[dev.mgmt_ipv4].append(f"{dev.name} mgmt")
        if not _usable_in(dev.mgmt_ipv4, mgmt):
            out.append(
                Violation(
                    INVALID_ADDRESS,
                    f"fabric.yml: devices.{dev.name}",
                    f"mgmt_ipv4 {dev.mgmt_ipv4} is not a usable address in {mgmt}",
                )
            )
        if dev.loopback is not None:
            owners[dev.loopback.network_address].append(f"{dev.name} loopback")
    for link in bundle.fabric.links:
        kind = link_kind(devices, link)
        if kind is None:
            continue
        a_ip, z_ip = endpoint_ips(kind, link)
        for ep, ip in ((link.a, a_ip), (link.z, z_ip)):
            if ip is not None:
                owners[ip].append(f"{ep.device} {ep.port}")
    for ip, who in sorted(owners.items()):
        if len(who) > 1:
            out.append(
                Violation(
                    DUPLICATE_IP, f"address {ip}", f"assigned more than once: {', '.join(who)}"
                )
            )
    return out


def _check_overlaps(bundle: IntentBundle) -> list[Violation]:
    """No two distinct subnet objects may overlap (none overlap by design)."""
    subnets: list[tuple[str, IPv4Network]] = [
        ("management subnet", bundle.fabric.management.subnet)
    ]
    subnets += [(f"link {lk.name}", lk.prefix) for lk in bundle.fabric.links]
    loopbacks = [
        (f"loopback {d.name}", d.loopback) for d in bundle.fabric.devices if d.loopback is not None
    ]
    out: list[Violation] = []
    for (n1, p1), (n2, p2) in combinations(subnets + loopbacks, 2):
        if n1.startswith("loopback") and n2.startswith("loopback"):
            continue  # identical loopbacks are reported as DUPLICATE_IP
        if p1.overlaps(p2):
            out.append(Violation(SUBNET_OVERLAP, f"{n1} / {n2}", f"{p1} overlaps {p2}"))
    return out


def _check_asns(bundle: IntentBundle) -> list[Violation]:
    out: list[Violation] = []
    spines = [d for d in bundle.fabric.devices if d.role is Role.SPINE and d.asn is not None]
    leaves = [d for d in bundle.fabric.devices if d.role is Role.LEAF and d.asn is not None]
    spine_asns = sorted({d.asn for d in spines if d.asn is not None})
    if len(spine_asns) > 1:
        out.append(
            Violation(
                SPINE_ASN_MISMATCH,
                "fabric.yml: devices",
                f"all spines must share one ASN by design, found {spine_asns}",
            )
        )
    by_asn: dict[int, list[str]] = defaultdict(list)
    for leaf in leaves:
        assert leaf.asn is not None  # noqa: S101 (narrowing; filtered above)
        by_asn[leaf.asn].append(leaf.name)
    for asn, names in sorted(by_asn.items()):
        if len(names) > 1:
            out.append(
                Violation(
                    ASN_COLLISION,
                    "fabric.yml: devices",
                    f"leaves {', '.join(names)} share AS{asn}; each leaf needs a unique ASN",
                )
            )
        if asn in spine_asns:
            out.append(
                Violation(
                    ASN_COLLISION,
                    "fabric.yml: devices",
                    f"leaf {', '.join(names)} uses spine AS{asn}; that would "
                    "need allowas-in, which is forbidden",
                )
            )
    return out


def _check_gateways(bundle: IntentBundle, devices: Mapping[str, Device]) -> list[Violation]:
    out: list[Violation] = []
    for link in bundle.fabric.links:
        if link_kind(devices, link) != "host":
            continue
        host = devices[link.z.device]
        if link.a.ip is not None and host.gateway != link.a.ip:
            out.append(
                Violation(
                    GATEWAY_MISMATCH,
                    f"fabric.yml: devices.{host.name}",
                    f"gateway {host.gateway} must be the leaf address "
                    f"{link.a.ip} on link {link.name}",
                )
            )
    return out


def _check_policies(bundle: IntentBundle, devices: Mapping[str, Device]) -> list[Violation]:
    out: list[Violation] = []
    sets = {p.name: p for p in bundle.policies.prefix_sets}
    policies = {p.name: p for p in bundle.policies.policies}
    mgmt = bundle.fabric.management.subnet

    for policy in bundle.policies.policies:
        loc = f"policies.yml: policies.{policy.name}"
        for rule in policy.rules:
            if rule.match_prefix_set not in sets:
                out.append(
                    Violation(
                        UNKNOWN_REFERENCE,
                        f"{loc} seq {rule.seq}",
                        f"prefix set {rule.match_prefix_set!r} is not defined",
                    )
                )
        if may_permit_within(policy, sets, mgmt):
            out.append(
                Violation(
                    MGMT_PREFIX_PERMITTED,
                    loc,
                    f"policy can permit routes inside the management subnet {mgmt}",
                )
            )
        if evaluate(policy, sets, DEFAULT_ROUTE) == "permit":
            out.append(Violation(DEFAULT_ROUTE_PERMITTED, loc, "policy permits 0.0.0.0/0"))

    bgp = bundle.fabric.bgp
    intended = sorted(
        {d.loopback for d in bundle.fabric.devices if d.loopback is not None}
        | {lk.prefix for lk in bundle.fabric.links if link_kind(devices, lk) == "host"}
    )
    for field, name, direction in (
        ("bgp.import_policy", bgp.import_policy, "import"),
        ("bgp.export_policy", bgp.export_policy, "export"),
    ):
        bound = policies.get(name)
        if bound is None:
            out.append(
                Violation(
                    UNKNOWN_REFERENCE,
                    f"fabric.yml: {field}",
                    f"policy {name!r} is not defined in policies.yml",
                )
            )
            continue
        if bound.direction != direction:
            out.append(
                Violation(
                    POLICY_DIRECTION_MISMATCH,
                    f"fabric.yml: {field}",
                    f"policy {name!r} has direction {bound.direction}, expected {direction}",
                )
            )
        for prefix in intended:
            if evaluate(bound, sets, prefix) != "permit":
                out.append(
                    Violation(
                        INTENDED_PREFIX_DENIED,
                        f"policies.yml: policies.{name}",
                        f"intended prefix {prefix} would be denied",
                    )
                )
    return out


def _check_telemetry_targets(
    bundle: IntentBundle, devices: Mapping[str, Device]
) -> list[Violation]:
    out: list[Violation] = []
    for name in bundle.telemetry.polling.targets:
        dev = devices.get(name)
        if dev is None:
            out.append(
                Violation(
                    TELEMETRY_TARGET_UNKNOWN,
                    "telemetry.yml: polling.targets",
                    f"target {name!r} is not in the fabric inventory",
                )
            )
        elif not dev.role.is_switch:
            out.append(
                Violation(
                    TELEMETRY_TARGET_INVALID,
                    "telemetry.yml: polling.targets",
                    f"target {name!r} is a {dev.role.value}; only switches are polled",
                )
            )
    return out


def _check_gnmi(bundle: IntentBundle, devices: Mapping[str, Device]) -> list[Violation]:
    """gNMI targets: known environment, selected switch, gNMI-capable effective platform."""
    gnmi = bundle.telemetry.gnmi
    if gnmi is None:
        return []
    out: list[Violation] = []
    loc = "telemetry.yml: gnmi"
    out += [
        Violation(DUPLICATE_NAME, f"{loc}.subscriptions", f"name {n!r} is defined more than once")
        for n in _dupes(s.name for s in gnmi.subscriptions)
    ]
    for env, targets in sorted(gnmi.targets.items()):
        tloc = f"{loc}.targets.{env}"
        environment = bundle.environments.get(env)
        if environment is None:
            out.append(Violation(UNKNOWN_REFERENCE, tloc, f"environment {env!r} is not defined"))
            continue
        out += [
            Violation(DUPLICATE_NAME, tloc, f"target {n!r} is listed more than once")
            for n in _dupes(targets)
        ]
        for name in targets:
            dev = devices.get(name)
            if dev is None:
                out.append(
                    Violation(
                        TELEMETRY_TARGET_UNKNOWN,
                        tloc,
                        f"target {name!r} is not in the fabric inventory",
                    )
                )
            elif not dev.role.is_switch:
                out.append(
                    Violation(
                        TELEMETRY_TARGET_INVALID,
                        tloc,
                        f"target {name!r} is a {dev.role.value}; only switches stream gNMI",
                    )
                )
            elif name not in environment.devices:
                out.append(
                    Violation(
                        UNKNOWN_REFERENCE,
                        tloc,
                        f"target {name!r} is not selected in environment {env!r}",
                    )
                )
            else:
                kind = effective_platform_kind(bundle, env, dev)
                if kind not in GNMI_CAPABLE_KINDS:
                    out.append(
                        Violation(
                            GNMI_TARGET_UNSUPPORTED,
                            tloc,
                            f"target {name!r} runs {kind} in {env!r}, which has no gNMI server "
                            f"(gNMI-capable kinds: {', '.join(sorted(GNMI_CAPABLE_KINDS))})",
                        )
                    )
    return out


def _check_platform_overrides(
    bundle: IntentBundle, env: str, devices: Mapping[str, Device]
) -> list[Violation]:
    environment = bundle.environments[env]
    loc = f"environments/{env}.yml: platform_overrides"
    out: list[Violation] = []
    platform = bundle.fabric.platform
    for name, kind in sorted(environment.platform_overrides.items()):
        dev = devices.get(name)
        if name not in environment.devices or dev is None:
            out.append(
                Violation(
                    PLATFORM_OVERRIDE_INVALID, loc, f"{name!r} is not a device of this environment"
                )
            )
        elif not dev.role.is_switch:
            out.append(
                Violation(
                    PLATFORM_OVERRIDE_INVALID,
                    loc,
                    f"{name!r} is a {dev.role.value}; only switches take platform overrides",
                )
            )
        elif kind == "sonic-vm" and (
            platform.switch_vm_image is None or platform.switch_vm_resources is None
        ):
            out.append(
                Violation(
                    PLATFORM_IMAGE_MISSING,
                    loc,
                    f"{name!r} -> sonic-vm needs platform.switch_vm_image and "
                    "platform.switch_vm_resources in fabric.yml",
                )
            )
    return out


# --------------------------------------------------------------------------- environment


def check_environment(bundle: IntentBundle, env: str) -> list[Violation]:
    loc = f"environments/{env}.yml"
    environment = bundle.environments.get(env)
    if environment is None:
        return [Violation(UNKNOWN_REFERENCE, loc, f"environment {env!r} is not defined")]
    out: list[Violation] = []
    devices = {d.name: d for d in bundle.fabric.devices}
    out += [
        Violation(DUPLICATE_NAME, loc, f"device {n!r} is listed more than once")
        for n in _dupes(environment.devices)
    ]
    unknown = sorted(n for n in set(environment.devices) if n not in devices)
    out += [
        Violation(UNKNOWN_REFERENCE, loc, f"device {n!r} is not defined in fabric.yml")
        for n in unknown
    ]

    out += _check_platform_overrides(bundle, env, devices)

    selected = {n: devices[n] for n in environment.devices if n in devices}
    spines = sorted(n for n, d in selected.items() if d.role is Role.SPINE)
    leaves = sorted(n for n, d in selected.items() if d.role is Role.LEAF)
    hosts = sorted(n for n, d in selected.items() if d.role is Role.HOST)
    if not spines or not leaves:
        out.append(
            Violation(
                TOPOLOGY_INCOMPLETE, loc, "an environment needs at least one spine and one leaf"
            )
        )

    links = environment_links(bundle, env)
    kinds = [(lk, link_kind(devices, lk)) for lk in links]
    fabric_pairs = Counter((lk.a.device, lk.z.device) for lk, kind in kinds if kind == "fabric")
    for leaf in leaves:
        for spine in spines:
            if fabric_pairs[(spine, leaf)] == 0:
                out.append(
                    Violation(
                        TOPOLOGY_MISSING_LINK,
                        loc,
                        f"leaf {leaf} has no link to spine {spine}; every "
                        "leaf must connect to every selected spine",
                    )
                )
    host_links = [lk for lk, kind in kinds if kind == "host"]
    for leaf in leaves:
        count = sum(1 for lk in host_links if lk.a.device == leaf)
        if count != 1:
            out.append(
                Violation(
                    TOPOLOGY_HOST_LINKS,
                    loc,
                    f"leaf {leaf} has {count} host links in this environment; "
                    "exactly one is required",
                )
            )
    for host in hosts:
        count = sum(1 for lk in host_links if lk.z.device == host)
        if count != 1:
            out.append(
                Violation(
                    TOPOLOGY_HOST_LINKS,
                    loc,
                    f"host {host} has {count} links to selected leaves; exactly one is required",
                )
            )

    sessions = derive_sessions(
        devices, links, bundle.fabric.bgp.import_policy, bundle.fabric.bgp.export_policy
    )
    out += [
        Violation(BGP_NEIGHBOR_MISMATCH, f"{loc} {s.local_device}->{s.peer_device}", reason)
        for s, reason in session_symmetry_problems(sessions)
    ]

    targets = set(bundle.telemetry.polling.targets)
    for name in sorted(spines + leaves):
        if name not in targets:
            out.append(
                Violation(
                    TELEMETRY_TARGET_MISSING,
                    loc,
                    f"switch {name} is not a telemetry polling target",
                )
            )
    return out


def validate_intent(bundle: IntentBundle, envs: Iterable[str] | None = None) -> list[Violation]:
    """Run global checks plus environment checks for ``envs`` (default: all)."""
    selected = sorted(bundle.environments) if envs is None else list(envs)
    out = check_global(bundle)
    for env in selected:
        out += check_environment(bundle, env)
    return sorted(set(out), key=lambda v: (v.location, v.code, v.message))
