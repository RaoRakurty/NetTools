"""Read-only incident diagnosis: compare intent vs actual and classify the cause.

``observe`` reads (never writes) the involved devices: managed CONFIG_DB scope and
owned FRR constructs (diffed against the generated candidate), APPL_DB port
admin/oper state, BGP summary and services. ``classify`` is pure, so every cause is
unit-testable without a lab. Order of the rules (first match wins):

1. MAINTENANCE          a declared maintenance window covers an involved device
2. DEVICE_UNREACHABLE   an involved device cannot be read (docker exec / supervisord)
3. TELEMETRY_LOSS       only telemetry-path alerts and the devices read fine
4. CONFIG_DRIFT         running differs from intent in the managed scope:
                        PORT admin_status only -> ``restore-port-admin-state``;
                        owned FRR only (bounded) -> ``reapply-owned-frr``;
                        anything else / several devices -> no allowlisted action
5. LINK_FAILURE         intent + running admin up on both ends, oper down on either
6. PROTOCOL_FAILURE     link oper up both ends, config intact, session not Established
                        -> ``reset-bgp-session`` only if the leaf keeps another
                        Established uplink (redundancy)
7. UNKNOWN              nothing above matches (e.g. no fault visible any more)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from netops360.domain.models import Role
from netops360.errors import NetOps360Error
from netops360.incidents.correlate import TELEMETRY_ALERTS
from netops360.incidents.models import Cause
from netops360.lab.generated import GeneratedEnv
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.validation.live import REQUIRED_SERVICES

MAX_FRR_DELTA_LINES = 40


@dataclass
class DeviceObs:
    device: str
    reachable: bool = True
    error: str | None = None
    config_patch: list[dict[str, Any]] = field(default_factory=list)
    frr_delta: list[str] = field(default_factory=list)
    frr_error: str | None = None
    # port -> {"cfg_admin": CONFIG_DB admin_status, "admin": APPL_DB, "oper": APPL_DB}
    ports: dict[str, dict[str, str]] = field(default_factory=dict)
    bgp: dict[str, dict[str, Any]] = field(default_factory=dict)  # peer_ip -> state/pfx
    services_down: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class IncidentContext:
    incident_id: str
    domain_kind: str
    link: str | None
    devices: tuple[str, ...]
    alertnames: tuple[str, ...]
    maintenance: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Diagnosis:
    cause: Cause
    summary: str
    action: str | None = None
    target_device: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    refusal: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cause": str(self.cause),
            "summary": self.summary,
            "action": self.action,
            "target_device": self.target_device,
            "params": self.params,
            "refusal": self.refusal,
        }


# --------------------------------------------------------------------------- topology


@dataclass(frozen=True)
class LinkEnds:
    name: str
    a: str
    a_port: str
    a_ip: str
    z: str
    z_port: str
    z_ip: str
    kind: str


def link_ends(gen: GeneratedEnv, link: str) -> LinkEnds | None:
    for d in gen.devices.values():
        for i in d.interfaces:
            if i.link != link or d.name > i.peer_device:
                continue
            peer = gen.devices[i.peer_device]
            pi = next(p for p in peer.interfaces if p.link == link)
            return LinkEnds(
                link,
                d.name,
                i.port,
                str(i.address.ip),
                peer.name,
                pi.port,
                str(pi.address.ip),
                i.link_kind,
            )
    return None


def involved_devices(gen: GeneratedEnv, ctx: IncidentContext) -> list[str]:
    devs = set(ctx.devices)
    if ctx.link:
        ends = link_ends(gen, ctx.link)
        if ends is not None:
            devs |= {ends.a, ends.z}
    return sorted(d for d in devs if d in gen.devices and gen.devices[d].role.is_switch)


# --------------------------------------------------------------------------- observe


def observe_device(gen: GeneratedEnv, c: SonicClient) -> DeviceObs:
    name = c.device
    obs = DeviceObs(name)
    try:
        svc = c.services()
        obs.services_down = [s for s in REQUIRED_SERVICES if svc.get(s) != "RUNNING"]
        running = c.config_db()
    except NetOps360Error as exc:
        obs.reachable, obs.error = False, f"{type(exc).__name__}: {exc}"
        return obs
    cand = gen.candidate_config_db(name)
    try:
        obs.config_patch = compute_patch(running, cand)
    except ValueError as exc:
        obs.config_patch = [{"op": "unparseable", "error": str(exc)}]
    try:
        obs.frr_delta = compute_delta(
            parse_frr_config(c.frr_running_config()), parse_frr_config(gen.candidate_frr(name))
        )
    except (NetOps360Error, ValueError) as exc:
        obs.frr_error = f"{type(exc).__name__}: {exc}"
    for i in gen.devices[name].interfaces:
        cfg_admin = str(running.get("PORT", {}).get(i.port, {}).get("admin_status", ""))
        try:
            st = c.port_oper_status(i.port)
        except NetOps360Error:
            st = {"admin_status": "?", "oper_status": "?"}
        obs.ports[i.port] = {
            "cfg_admin": cfg_admin,
            "admin": st.get("admin_status", ""),
            "oper": st.get("oper_status", ""),
            "link": i.link,
            "peer_device": i.peer_device,
        }
    try:
        for ip, p in c.bgp_summary().items():
            obs.bgp[ip] = {"state": p.state, "pfx_rcd": p.pfx_rcd}
    except NetOps360Error as exc:
        obs.bgp = {"error": {"state": f"unreadable: {exc}", "pfx_rcd": 0}}
    return obs


def observe(
    gen: GeneratedEnv, switches: dict[str, SonicClient], devices: list[str]
) -> dict[str, DeviceObs]:
    return {d: observe_device(gen, switches[d]) for d in devices if d in switches}


# --------------------------------------------------------------------------- classify


def _port_admin_only(patch: list[dict[str, Any]]) -> list[str] | None:
    """Ports whose admin_status the patch sets, if that is ALL the patch does."""
    ports: list[str] = []
    for op in patch:
        parts = str(op.get("path", "")).split("/")
        if (
            op.get("op") in ("replace", "add")
            and len(parts) == 4
            and parts[1] == "PORT"
            and parts[3] == "admin_status"
            and op.get("value") == "up"
        ):
            ports.append(parts[2])
        else:
            return None
    return sorted(ports) if ports else None


def _peer_ip(gen: GeneratedEnv, device: str, peer_device: str) -> str | None:
    for p in gen.expectations["bgp"]["devices"].get(device, {}).get("peers", []):
        if p["peer_device"] == peer_device:
            return str(p["peer_ip"])
    return None


def _other_uplink_up(gen: GeneratedEnv, obs: DeviceObs, leaf: str, spine: str) -> bool:
    for p in gen.expectations["bgp"]["devices"][leaf]["peers"]:
        if p["peer_device"] == spine:
            continue
        s = obs.bgp.get(str(p["peer_ip"]))
        if s is not None and s["state"] == "Established" and int(s["pfx_rcd"]) > 0:
            return True
    return False


def classify(  # noqa: PLR0911
    gen: GeneratedEnv, ctx: IncidentContext, obs: dict[str, DeviceObs]
) -> Diagnosis:
    ev = {"observations": {d: o.as_dict() for d, o in obs.items()}, "alerts": ctx.alertnames}
    devices = sorted(obs)
    if ctx.maintenance:
        wins = [w.get("window_id") for w in ctx.maintenance]
        return Diagnosis(
            Cause.MAINTENANCE,
            f"declared maintenance window(s) {wins} cover {devices or list(ctx.devices)}",
            refusal="maintenance shutdowns are never auto-fixed",
            evidence=ev,
        )
    unreachable = [d for d, o in obs.items() if not o.reachable]
    if unreachable:
        return Diagnosis(
            Cause.DEVICE_UNREACHABLE,
            f"cannot read {unreachable}: {[obs[d].error for d in unreachable]}",
            refusal="full device outages are never auto-fixed",
            evidence=ev,
        )
    if not devices and ctx.domain_kind != "telemetry":
        return Diagnosis(
            Cause.UNKNOWN,
            f"alerts {list(ctx.alertnames)} map to no switch in intent",
            refusal="unknown causes are never auto-fixed",
            evidence=ev,
        )
    if ctx.alertnames and all(a in TELEMETRY_ALERTS for a in ctx.alertnames):
        return Diagnosis(
            Cause.TELEMETRY_LOSS,
            f"only telemetry-path alerts ({sorted(set(ctx.alertnames))}); devices "
            f"{devices or 'n/a'} answer direct reads",
            refusal="telemetry loss is not a network fault; fix the collector path",
            evidence=ev,
        )
    drifted = {d: o for d, o in obs.items() if o.config_patch or o.frr_delta or o.frr_error}
    if drifted:
        if len(drifted) > 1:
            return Diagnosis(
                Cause.CONFIG_DRIFT,
                f"running config differs from intent on several devices {sorted(drifted)}",
                refusal="drift on more than one device exceeds a single bounded action",
                evidence=ev,
            )
        dev, o = next(iter(drifted.items()))
        if o.frr_error:
            return Diagnosis(
                Cause.CONFIG_DRIFT,
                f"{dev}: owned FRR constructs unparseable ({o.frr_error})",
                refusal="unsupported/unparseable FRR drift is outside the allowlist",
                evidence=ev,
            )
        ports = _port_admin_only(o.config_patch)
        if o.config_patch and ports is not None and not o.frr_delta:
            return Diagnosis(
                Cause.CONFIG_DRIFT,
                f"{dev}: PORT admin_status of {ports} is down in running CONFIG_DB but up in "
                "intent",
                action="restore-port-admin-state",
                target_device=dev,
                params={"ports": ports, "patch": o.config_patch},
                evidence=ev,
            )
        if o.frr_delta and not o.config_patch:
            if len(o.frr_delta) > MAX_FRR_DELTA_LINES:
                return Diagnosis(
                    Cause.CONFIG_DRIFT,
                    f"{dev}: owned FRR drift of {len(o.frr_delta)} lines",
                    refusal=f"FRR delta exceeds the bounded size ({MAX_FRR_DELTA_LINES} lines)",
                    evidence=ev,
                )
            return Diagnosis(
                Cause.CONFIG_DRIFT,
                f"{dev}: owned FRR constructs differ from intent ({len(o.frr_delta)} delta lines)",
                action="reapply-owned-frr",
                target_device=dev,
                params={"frr_delta": o.frr_delta},
                evidence=ev,
            )
        return Diagnosis(
            Cause.CONFIG_DRIFT,
            f"{dev}: CONFIG_DB drift outside PORT admin_status ({len(o.config_patch)} ops) "
            f"and/or mixed FRR drift",
            refusal="drift outside the allowlisted scope",
            evidence=ev,
        )
    ends = link_ends(gen, ctx.link) if ctx.link else None
    links = [ends] if ends is not None else _links_of(gen, devices)
    for lk in links:
        if lk.a not in obs or lk.z not in obs:
            continue
        pa, pz = obs[lk.a].ports.get(lk.a_port, {}), obs[lk.z].ports.get(lk.z_port, {})
        admin_up = all(p.get("cfg_admin") == "up" and p.get("admin") == "up" for p in (pa, pz))
        oper_down = [
            f"{d}:{port}"
            for d, port, p in ((lk.a, lk.a_port, pa), (lk.z, lk.z_port, pz))
            if p.get("oper") != "up"
        ]
        if admin_up and oper_down:
            return Diagnosis(
                Cause.LINK_FAILURE,
                f"link {lk.name}: admin up on both ends (intent and running) but oper down on "
                f"{oper_down} (carrier lost)",
                refusal="physical link loss is never auto-fixed",
                params={"link": lk.name, "oper_down": oper_down},
                evidence=ev,
            )
    for lk in links:
        if lk.a not in obs or lk.z not in obs or lk.kind != "fabric":
            continue
        down = {
            d: obs[d].bgp.get(ip, {}).get("state", "ABSENT")
            for d, ip in ((lk.a, lk.z_ip), (lk.z, lk.a_ip))
            if obs[d].bgp.get(ip, {}).get("state") != "Established"
        }
        if not down:
            continue
        leaf = lk.a if gen.devices[lk.a].role is Role.LEAF else lk.z
        spine = lk.z if leaf == lk.a else lk.a
        peer_ip = _peer_ip(gen, leaf, spine)
        params = {"link": lk.name, "device": leaf, "peer_device": spine, "peer_ip": peer_ip}
        if not _other_uplink_up(gen, obs[leaf], leaf, spine):
            return Diagnosis(
                Cause.PROTOCOL_FAILURE,
                f"BGP on {lk.name} not Established ({down}) with config intact and link up, "
                f"but {leaf} has no other Established uplink",
                refusal="no redundancy: resetting the only path is not allowed automatically",
                params=params,
                evidence=ev,
            )
        return Diagnosis(
            Cause.PROTOCOL_FAILURE,
            f"BGP on {lk.name} not Established ({down}) with config intact and link oper up on "
            "both ends",
            action="reset-bgp-session",
            target_device=leaf,
            params=params,
            evidence=ev,
        )
    down_svc = {d: o.services_down for d, o in obs.items() if o.services_down}
    if down_svc:
        return Diagnosis(
            Cause.UNKNOWN,
            f"required services not RUNNING {down_svc}",
            refusal="service failures are not in the remediation allowlist",
            evidence=ev,
        )
    return Diagnosis(
        Cause.UNKNOWN,
        f"no deviation from intent observed on {devices} (transient, or outside what "
        "diagnosis reads)",
        refusal="unknown causes are never auto-fixed",
        evidence=ev,
    )


def _links_of(gen: GeneratedEnv, devices: list[str]) -> list[LinkEnds]:
    names = sorted(
        {i.link for d in devices for i in gen.devices[d].interfaces if i.link_kind == "fabric"}
    )
    return [e for n in names if (e := link_ends(gen, n)) is not None]
