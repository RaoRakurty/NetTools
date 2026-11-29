"""Live checks against a running lab. Every check is a read except the bypass test.

Each check returns a :class:`CheckResult`; :class:`LiveContext` records it into
the evidence bundle. Expectations come from the generated artifacts
(``validation/expectations.json``, ``model/*.json``, candidates), never from
observation.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network
from typing import Any

from netops360.domain.derive import DeviceModel
from netops360.errors import CommandError, NetOps360Error, RecoveryRequiredError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.sonic.client import PINNED_IDENTITY, SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config

REQUIRED_SERVICES = (
    "redis-server",
    "syncd",
    "orchagent",
    "portsyncd",
    "portmgrd",
    "intfmgrd",
    "fpmsyncd",
    "zebra",
    "bgpd",
)


@dataclass
class CheckResult:
    name: str
    device: str
    passed: bool
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class LiveContext:
    gen: GeneratedEnv
    switches: dict[str, SonicClient]
    hosts: dict[str, HostClient]
    recorder: EvidenceRecorder | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def record(self, r: CheckResult) -> CheckResult:
        if self.recorder is not None:
            self.recorder.result(r.name, r.passed, r.device, **r.detail)
        return r


# --------------------------------------------------------------------------- switch checks


def check_identity(client: SonicClient) -> CheckResult:
    v = client.version()
    got = {k: getattr(v, k) for k in PINNED_IDENTITY}
    return CheckResult("sonic-identity", client.device, got == PINNED_IDENTITY, v.as_dict())


def check_interface_mapping(client: SonicClient, dev: DeviceModel) -> CheckResult:
    observed = client.interface_mapping()
    rows = []
    ok = True
    for iface in dev.interfaces:
        seen = observed.get(iface.clab_iface, "ABSENT")
        rows.append({"clab": iface.clab_iface, "intent_port": iface.port, "observed_port": seen})
        ok &= seen == iface.port
    return CheckResult(
        "interface-mapping", client.device, ok, {"links": rows, "lanemap_join": observed}
    )


def check_services(client: SonicClient) -> CheckResult:
    svc = client.services()
    bad = {s: svc.get(s, "ABSENT") for s in REQUIRED_SERVICES if svc.get(s) != "RUNNING"}
    return CheckResult(
        "services-running",
        client.device,
        not bad,
        {"required": list(REQUIRED_SERVICES), "bad": bad},
    )


def check_interfaces(client: SonicClient, dev: DeviceModel) -> CheckResult:
    addrs = {(a.ifname, str(a.address)) for a in client.addresses()}
    rows = []
    ok = True
    for iface in dev.interfaces:
        status = client.port_oper_status(iface.port)
        has_ip = (iface.port, str(iface.address)) in addrs
        good = has_ip and status["admin_status"] == "up" and status["oper_status"] == "up"
        ok &= good
        rows.append(
            {"port": iface.port, "address": str(iface.address), "ip_present": has_ip, **status}
        )
    if dev.loopback is not None:
        lo = ("Loopback0", str(dev.loopback))
        ok &= lo in addrs
        rows.append({"port": "Loopback0", "address": str(dev.loopback), "ip_present": lo in addrs})
    return CheckResult("interfaces-and-ips", client.device, ok, {"interfaces": rows})


def bgp_established(client: SonicClient, expected: dict[str, Any]) -> CheckResult:
    peers = client.bgp_summary()
    want = {p["peer_ip"]: p for p in expected["peers"]}
    rows = []
    ok = set(peers) == set(want)
    for ip, exp in sorted(want.items()):
        p = peers.get(ip)
        state = p.state if p else "ABSENT"
        good = p is not None and p.state == "Established" and p.remote_as == exp["peer_asn"]
        ok &= good
        rows.append(
            {
                "peer_ip": ip,
                "peer_device": exp["peer_device"],
                "remote_as": exp["peer_asn"],
                "state": state,
                "pfx_rcd": p.pfx_rcd if p else 0,
            }
        )
    extra = sorted(set(peers) - set(want))
    return CheckResult("bgp-established", client.device, ok, {"peers": rows, "unexpected": extra})


def check_routes(client: SonicClient, expected: list[dict[str, Any]]) -> CheckResult:
    asic = client.asic_db_route_prefixes()
    rows = []
    ok = True
    for exp in expected:
        prefix = exp["prefix"]
        want = tuple(sorted(exp["next_hops"]))
        frr = client.frr_route(prefix)
        kern = client.kernel_route(prefix)
        appl = client.appl_db_route(prefix)
        row = {
            "prefix": prefix,
            "expected_next_hops": list(want),
            "frr": {"protocol": frr.protocol, "next_hops": list(frr.next_hops)} if frr else None,
            "kernel": list(kern.next_hops) if kern else None,
            "appl_db": list(appl.next_hops) if appl else None,
            "asic_db": prefix in asic,
        }
        good = (
            frr is not None
            and frr.protocol == "bgp"
            and frr.next_hops == want
            and kern is not None
            and kern.next_hops == want
            and appl is not None
            and appl.next_hops == want
            and prefix in asic
        )
        ok &= good
        rows.append(row)
    return CheckResult("routes-frr-kernel-appl-asic", client.device, ok, {"routes": rows})


def check_running_vs_intended(client: SonicClient, gen: GeneratedEnv) -> CheckResult:
    patch = compute_patch(client.config_db(), gen.candidate_config_db(client.device))
    delta = compute_delta(
        parse_frr_config(client.frr_running_config()),
        parse_frr_config(gen.candidate_frr(client.device)),
    )
    return CheckResult(
        "running-vs-intended",
        client.device,
        not patch and not delta,
        {"config_db_patch": patch, "frr_delta": delta},
    )


def check_saved_vs_running(client: SonicClient) -> CheckResult:
    cfg_ok = client.saved_config_db() == client.config_db()
    frr_ok = not compute_delta(
        parse_frr_config(client.saved_frr_config()), parse_frr_config(client.frr_running_config())
    )
    return CheckResult(
        "saved-equals-running",
        client.device,
        cfg_ok and frr_ok,
        {
            "config_db": cfg_ok,
            "frr_owned_constructs": frr_ok,
            "digests": client.saved_file_digests(),
        },
    )


# --------------------------------------------------------------------------- host checks


def _host_iface(dev: DeviceModel) -> tuple[str, IPv4Address, IPv4Address]:
    data = next(i for i in dev.interfaces if i.link_kind == "host")
    assert dev.gateway is not None  # noqa: S101 (host invariant)
    return data.clab_iface, data.address.ip, dev.gateway


def check_host_config(host: HostClient, dev: DeviceModel, mgmt: IPv4Network) -> CheckResult:
    """eth1 has the data IP, default via the leaf on eth1, eth0 only the mgmt subnet."""
    iface, ip, gw = _host_iface(dev)
    addrs = host.addresses()
    routes = host.routes()
    has_ip = any(n == iface and a.ip == ip for n, a in addrs)
    defaults = [r for r in routes if r.dst == "default"]
    default_ok = len(defaults) == 1 and defaults[0].via == str(gw) and defaults[0].dev == iface
    eth0_routes = [r for r in routes if r.dev == "eth0"]
    eth0_ok = all(r.dst == str(mgmt) and r.via is None for r in eth0_routes)
    return CheckResult(
        "host-data-interface",
        host.device,
        has_ip and default_ok and eth0_ok,
        {
            "addresses": [f"{n} {a}" for n, a in addrs],
            "routes": [f"{r.dst} via {r.via} dev {r.dev}" for r in routes],
            "data_ip_present": has_ip,
            "default_via_leaf_on_data_if": default_ok,
            "eth0_only_connected_mgmt": eth0_ok,
        },
    )


def ping_pair(ctx: LiveContext, src: str, dst: str, *, attempts: int = 1) -> CheckResult:
    """Data-plane ping from host data IP to host data IP (retries are safe reads)."""
    src_dev, dst_dev = ctx.gen.devices[src], ctx.gen.devices[dst]
    _, src_ip, _ = _host_iface(src_dev)
    _, dst_ip, _ = _host_iface(dst_dev)
    ok, res = False, None
    for i in range(attempts):
        ok, res = ctx.hosts[src].ping(src_ip, dst_ip)
        if ok:
            break
        if i + 1 < attempts:
            ctx.sleep(3)
    assert res is not None  # noqa: S101
    summary = [
        line for line in res.stdout.splitlines() if "packets" in line or "round-trip" in line
    ]
    return CheckResult(
        "host-ping",
        src,
        ok,
        {
            "src_ip": str(src_ip),
            "dst": dst,
            "dst_ip": str(dst_ip),
            "summary": summary,
            "rc": res.returncode,
        },
    )


# --------------------------------------------------------------------------- waiting helpers


def wait_for(
    ctx: LiveContext, probe: Callable[[], CheckResult], timeout_s: float, interval_s: float = 3
) -> CheckResult:
    """Poll a read-only check until it passes or the timeout elapses."""
    deadline = ctx.clock() + timeout_s
    while True:
        try:
            r = probe()
        except (CommandError, NetOps360Error) as exc:
            r = CheckResult("wait", "", False, {"error": str(exc)})
        if r.passed or ctx.clock() >= deadline:
            return r
        ctx.sleep(interval_s)


# --------------------------------------------------------------------------- bypass test


@contextmanager
def port_shutdown(client: SonicClient, port: str) -> Iterator[None]:
    """Administratively shut ``port`` with the SONiC CLI; ALWAYS restore in finally."""
    try:
        client.transport.run(["config", "interface", "shutdown", port], timeout=120).check()
        yield
    finally:
        res = client.transport.run(["config", "interface", "startup", port], timeout=120)
        admin = client.config_db().get("PORT", {}).get(port, {}).get("admin_status")
        if admin != "up":
            raise RecoveryRequiredError(
                f"{client.device}: {port} admin_status={admin!r} "
                f"after startup (rc={res.returncode})"
            )


def bypass_negative_test(ctx: LiveContext, leaf: str, src: str, dst: str) -> list[CheckResult]:
    """Gate item: with the leaf's only uplink shut, host ping must FAIL; restored, it passes.

    Proves data-plane validation does not leak over the Docker mgmt network.
    """
    client = ctx.switches[leaf]
    dev = ctx.gen.devices[leaf]
    uplinks = [i.port for i in dev.interfaces if i.link_kind == "fabric"]
    if len(uplinks) != 1:
        raise NetOps360Error(f"{leaf} has {len(uplinks)} uplinks; bypass test needs exactly one")
    uplink = uplinks[0]
    dst_prefix = next(
        i.address.network for i in ctx.gen.devices[dst].interfaces if i.link_kind == "host"
    )
    results: list[CheckResult] = []

    def route_gone() -> CheckResult:
        k = client.kernel_route(str(dst_prefix))
        return CheckResult("route-withdrawn", leaf, k is None, {"prefix": str(dst_prefix)})

    with port_shutdown(client, uplink):
        status = client.port_oper_status(uplink)
        withdrawn = wait_for(ctx, route_gone, timeout_s=60)
        neg = ping_pair(ctx, src, dst)
        results.append(
            CheckResult(
                "bypass-negative-ping-fails",
                src,
                (not neg.passed) and withdrawn.passed,
                {
                    "leaf": leaf,
                    "shut_port": uplink,
                    "port_status_while_shut": status,
                    "route_to_dst_withdrawn_on_leaf": withdrawn.passed,
                    "ping": neg.detail,
                },
            )
        )
    # restored: BGP back, then ping passes again
    bgp = wait_for(
        ctx, lambda: bgp_established(client, ctx.gen.expectations["bgp"]["devices"][leaf]), 180
    )
    pos = ping_pair(ctx, src, dst, attempts=10)
    results.append(
        CheckResult(
            "bypass-restored-ping-passes",
            src,
            bgp.passed and pos.passed,
            {"leaf": leaf, "restored_port": uplink, "bgp": bgp.detail, "ping": pos.detail},
        )
    )
    return results
