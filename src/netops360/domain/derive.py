"""Derivation of the per-environment network model from validated intent.

Interface addresses and BGP sessions are computed from links and device ASNs,
so neighbor asymmetry cannot be expressed in intent (ADR-0003).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from itertools import combinations
from typing import Literal

from pydantic import BaseModel, ConfigDict

from netops360.domain.models import (
    Device,
    IntentBundle,
    Link,
    Management,
    Platform,
    Role,
)
from netops360.domain.ports import sonic_port_to_clab_iface

LinkKind = Literal["fabric", "host"]


class _Derived(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InterfaceModel(_Derived):
    port: str
    clab_iface: str
    address: IPv4Interface
    link: str
    link_kind: LinkKind
    peer_device: str
    peer_port: str


class BgpSession(_Derived):
    local_device: str
    local_asn: int
    local_ip: IPv4Address
    local_port: str
    peer_device: str
    peer_asn: int
    peer_ip: IPv4Address
    import_policy: str
    export_policy: str


class DeviceModel(_Derived):
    name: str
    role: Role
    mgmt_ipv4: IPv4Address
    asn: int | None
    # Design choice: router-id = loopback address (not specified by the spec).
    router_id: IPv4Address | None
    loopback: IPv4Network | None
    gateway: IPv4Address | None
    interfaces: list[InterfaceModel]
    bgp_sessions: list[BgpSession]
    # Prefixes this device is intended to originate into BGP. Design choice:
    # leaves originate loopback + host subnet, spines originate their loopback.
    originated_prefixes: list[IPv4Network]
    # Fabric-wide BGP timers (keepalive, hold) in seconds; None = FRR defaults.
    bgp_timers: tuple[int, int] | None = None
    # Effective Containerlab kind: platform.switch_kind unless the environment
    # overrides it (platform_overrides), "linux" for hosts.
    platform_kind: str = "sonic-vs"

    @property
    def platform_overridden(self) -> bool:
        return self.role.is_switch and self.platform_kind != "sonic-vs"


class LinkModel(_Derived):
    name: str
    kind: LinkKind
    prefix: IPv4Network
    a_device: str
    a_port: str
    a_clab_iface: str
    a_ip: IPv4Address
    z_device: str
    z_port: str
    z_clab_iface: str
    z_ip: IPv4Address


class EnvironmentModel(_Derived):
    name: str
    platform: Platform
    management: Management
    devices: dict[str, DeviceModel]
    links: list[LinkModel]

    def sessions(self) -> list[BgpSession]:
        return [s for name in sorted(self.devices) for s in self.devices[name].bgp_sessions]

    def by_role(self, role: Role) -> list[DeviceModel]:
        return [d for _, d in sorted(self.devices.items()) if d.role is role]


# --------------------------------------------------------------------------- helpers


def link_kind(devices: Mapping[str, Device], link: Link) -> LinkKind | None:
    """Classify a link by endpoint roles; ``None`` for anything not allowed."""
    a = devices.get(link.a.device)
    z = devices.get(link.z.device)
    if a is None or z is None:
        return None
    if a.role is Role.SPINE and z.role is Role.LEAF:
        return "fabric"
    if a.role is Role.LEAF and z.role is Role.HOST:
        return "host"
    return None


def effective_platform_kind(bundle: IntentBundle, env: str, device: Device) -> str:
    """Containerlab kind of ``device`` in ``env`` (override, else the fabric default)."""
    if not device.role.is_switch:
        return bundle.fabric.platform.host_kind
    environment = bundle.environments.get(env)
    override = environment.platform_overrides.get(device.name) if environment else None
    return override or bundle.fabric.platform.switch_kind


def fabric_link_ips(prefix: IPv4Network) -> tuple[IPv4Address, IPv4Address]:
    """Spine (a-side) gets the even /31 address, leaf (z-side) the odd one."""
    return prefix.network_address, prefix.network_address + 1


def endpoint_ips(kind: LinkKind, link: Link) -> tuple[IPv4Address | None, IPv4Address | None]:
    if kind == "fabric":
        return fabric_link_ips(link.prefix)
    return link.a.ip, link.z.ip


def environment_links(bundle: IntentBundle, env: str) -> list[Link]:
    """Links whose both endpoints are selected by the environment."""
    selected = set(bundle.environments[env].devices)
    return [
        link
        for link in bundle.fabric.links
        if link.a.device in selected and link.z.device in selected
    ]


def derive_sessions(
    devices: Mapping[str, Device],
    links: Iterable[Link],
    import_policy: str,
    export_policy: str,
) -> list[BgpSession]:
    """Two device-side eBGP sessions per fabric link (one per end).

    Links that are not well-formed fabric links are skipped; validation
    reports them separately.
    """
    sessions: list[BgpSession] = []
    for link in links:
        if link_kind(devices, link) != "fabric" or link.prefix.prefixlen != 31:
            continue
        a, z = devices[link.a.device], devices[link.z.device]
        if a.asn is None or z.asn is None:
            continue
        a_ip, z_ip = fabric_link_ips(link.prefix)
        for local, local_ip, local_port, peer, peer_ip in (
            (a, a_ip, link.a.port, z, z_ip),
            (z, z_ip, link.z.port, a, a_ip),
        ):
            assert local.asn is not None and peer.asn is not None  # noqa: S101 (narrowing)
            sessions.append(
                BgpSession(
                    local_device=local.name,
                    local_asn=local.asn,
                    local_ip=local_ip,
                    local_port=local_port,
                    peer_device=peer.name,
                    peer_asn=peer.asn,
                    peer_ip=peer_ip,
                    import_policy=import_policy,
                    export_policy=export_policy,
                )
            )
    return sorted(sessions, key=lambda s: (s.local_device, s.peer_device, int(s.peer_ip)))


def session_symmetry_problems(sessions: Sequence[BgpSession]) -> list[tuple[BgpSession, str]]:
    """Check that every device-side session has a matching reverse session.

    Returns ``(session, reason)`` pairs; empty means symmetric.
    """
    problems: list[tuple[BgpSession, str]] = []
    for s in sessions:
        if s.local_asn == s.peer_asn:
            problems.append((s, "local and peer ASN are equal; only eBGP is intended"))
        reverse = [
            r
            for r in sessions
            if r.local_device == s.peer_device
            and r.peer_device == s.local_device
            and r.local_ip == s.peer_ip
        ]
        if len(reverse) != 1:
            problems.append(
                (
                    s,
                    f"expected exactly one reverse session on {s.peer_device} "
                    f"with local_ip {s.peer_ip}, found {len(reverse)}",
                )
            )
            continue
        r = reverse[0]
        if r.peer_ip != s.local_ip:
            problems.append((s, f"reverse session peers {r.peer_ip}, expected {s.local_ip}"))
        if r.peer_asn != s.local_asn or r.local_asn != s.peer_asn:
            problems.append(
                (
                    s,
                    f"ASN mismatch: {s.local_device} AS{s.local_asn}->AS{s.peer_asn} vs "
                    f"{r.local_device} AS{r.local_asn}->AS{r.peer_asn}",
                )
            )
    return problems


# --------------------------------------------------------------------------- model


def build_environment(bundle: IntentBundle, env: str) -> EnvironmentModel:
    """Build the derived model. Call only on intent that passed validation."""
    fabric = bundle.fabric
    devices = {d.name: d for d in fabric.devices}
    selected = sorted(bundle.environments[env].devices)
    links = sorted(environment_links(bundle, env), key=lambda lk: lk.name)

    link_models: list[LinkModel] = []
    interfaces: dict[str, list[InterfaceModel]] = {name: [] for name in selected}
    originated: dict[str, list[IPv4Network]] = {name: [] for name in selected}

    for link in links:
        kind = link_kind(devices, link)
        if kind is None:
            raise ValueError(f"link {link.name} is not valid; validate intent first")
        a_ip, z_ip = endpoint_ips(kind, link)
        if a_ip is None or z_ip is None:
            raise ValueError(f"link {link.name} lacks addresses; validate intent first")
        a_iface = sonic_port_to_clab_iface(link.a.port)
        # Hosts (linux kind) use their Linux name directly; switches derive it.
        z_iface = sonic_port_to_clab_iface(link.z.port) if kind == "fabric" else link.z.port
        link_models.append(
            LinkModel(
                name=link.name,
                kind=kind,
                prefix=link.prefix,
                a_device=link.a.device,
                a_port=link.a.port,
                a_clab_iface=a_iface,
                a_ip=a_ip,
                z_device=link.z.device,
                z_port=link.z.port,
                z_clab_iface=z_iface,
                z_ip=z_ip,
            )
        )
        plen = link.prefix.prefixlen
        interfaces[link.a.device].append(
            InterfaceModel(
                port=link.a.port,
                clab_iface=a_iface,
                address=IPv4Interface(f"{a_ip}/{plen}"),
                link=link.name,
                link_kind=kind,
                peer_device=link.z.device,
                peer_port=link.z.port,
            )
        )
        interfaces[link.z.device].append(
            InterfaceModel(
                port=link.z.port,
                clab_iface=z_iface,
                address=IPv4Interface(f"{z_ip}/{plen}"),
                link=link.name,
                link_kind=kind,
                peer_device=link.a.device,
                peer_port=link.a.port,
            )
        )
        if kind == "host":
            originated[link.a.device].append(link.prefix)

    sessions = derive_sessions(devices, links, fabric.bgp.import_policy, fabric.bgp.export_policy)
    device_models: dict[str, DeviceModel] = {}
    for name in selected:
        dev = devices[name]
        if dev.loopback is not None:
            originated[name].append(dev.loopback)
        device_models[name] = DeviceModel(
            name=name,
            role=dev.role,
            mgmt_ipv4=dev.mgmt_ipv4,
            asn=dev.asn,
            router_id=dev.loopback.network_address if dev.loopback is not None else None,
            loopback=dev.loopback,
            gateway=dev.gateway,
            interfaces=sorted(interfaces[name], key=_iface_sort_key),
            bgp_sessions=[s for s in sessions if s.local_device == name],
            originated_prefixes=sorted(originated[name]),
            bgp_timers=(
                (fabric.bgp.timers.keepalive_seconds, fabric.bgp.timers.hold_seconds)
                if fabric.bgp.timers is not None and dev.asn is not None
                else None
            ),
            platform_kind=effective_platform_kind(bundle, env, dev),
        )
    return EnvironmentModel(
        name=env,
        platform=fabric.platform,
        management=fabric.management,
        devices=device_models,
        links=link_models,
    )


def _iface_sort_key(iface: InterfaceModel) -> tuple[int, str]:
    digits = "".join(ch for ch in iface.clab_iface if ch.isdigit())
    return (int(digits) if digits else -1, iface.clab_iface)


# --------------------------------------------------------------------------- expectations


def build_expectations(model: EnvironmentModel) -> dict[str, object]:
    """Validation expectations derived from the model.

    Expected ECMP width for a remote-leaf prefix equals the number of spines
    connected to both leaves. This encodes design intent (both spines share
    AS 65000, so the two AS paths are identical in length and content); FRR's
    actual multipath behaviour on the pinned image is verified live in Slice C.
    """
    spines = {d.name for d in model.by_role(Role.SPINE)}
    leaves = model.by_role(Role.LEAF)
    hosts = model.by_role(Role.HOST)

    bgp_devices: dict[str, object] = {}
    for dev in sorted(model.devices.values(), key=lambda d: d.name):
        if not dev.role.is_switch:
            continue
        bgp_devices[dev.name] = {
            "session_count": len(dev.bgp_sessions),
            "peers": [
                {
                    "peer_device": s.peer_device,
                    "peer_ip": str(s.peer_ip),
                    "peer_asn": s.peer_asn,
                    "local_ip": str(s.local_ip),
                }
                for s in dev.bgp_sessions
            ],
        }

    routes: dict[str, object] = {}
    for leaf in leaves:
        # next hop toward spine X = spine's address on this leaf's link to X
        nh_by_spine = {s.peer_device: s.peer_ip for s in leaf.bgp_sessions}
        expected: list[dict[str, object]] = []
        for other in model.devices.values():
            if other.name == leaf.name or not other.role.is_switch:
                continue
            if other.role is Role.SPINE:
                via = [other.name] if other.name in nh_by_spine else []
            else:
                other_spines = {s.peer_device for s in other.bgp_sessions}
                via = sorted(spines & other_spines & set(nh_by_spine))
            for prefix in other.originated_prefixes:
                expected.append(
                    {
                        "prefix": str(prefix),
                        "origin_device": other.name,
                        "ecmp_paths": len(via),
                        "next_hops": sorted(str(nh_by_spine[sp]) for sp in via),
                    }
                )
        routes[leaf.name] = sorted(expected, key=lambda r: IPv4Network(str(r["prefix"])))

    reachability = []
    for src, dst in combinations(hosts, 2):
        src_if = next(i for i in src.interfaces if i.link_kind == "host")
        dst_if = next(i for i in dst.interfaces if i.link_kind == "host")
        reachability.append(
            {
                "src": src.name,
                "src_ip": str(src_if.address.ip),
                "dst": dst.name,
                "dst_ip": str(dst_if.address.ip),
            }
        )

    return {
        "environment": model.name,
        "bgp": {
            "total_device_side_sessions": len(model.sessions()),
            "devices": bgp_devices,
        },
        "routes": routes,
        "host_reachability": reachability,
        "notes": [
            "Expectations encode intent; they are not observations.",
            (
                "ecmp_paths assumes FRR installs equal eBGP paths learned from both spines "
                "(shared spine AS 65000 => identical AS paths); verified live in Slice C."
            ),
            "Reachability is tested from host data interfaces only (never via mgmt eth0).",
        ],
    }
