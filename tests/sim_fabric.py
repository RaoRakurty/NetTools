"""SIMULATED FABRIC -- FOR OFFLINE TESTS ONLY (never used by live code paths).

A small stateful stand-in for the full lab's switches that answers exactly the
commands the change pipeline issues (structured reads, GCU checkpoint/rollback/
save, ``vtysh -f`` deltas for the owned constructs we change in tests, write
memory, ``clear bgp``). Unknown commands raise TransportError so a test never
silently passes on an unmodelled path. Output formats follow the captured real
sonic-vs outputs in tests/fixtures/contract/.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields
from typing import Any

from netops360.errors import TransportError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.sonic.frr_config import FrrOwnedConfig, parse_frr_config
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
)

from contract_fixtures import REPO_ROOT, fixture_text

TIMERS_LINE = " timers bgp 3 9\n"
_TIMERS_RE = re.compile(r"^timers bgp (\d+) (\d+)$")
_cache: dict[str, GeneratedEnv] = {}


def full_gen() -> GeneratedEnv:
    if "full" not in _cache:
        _cache["full"] = load_generated(
            REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", "full"
        )
    return _cache["full"]


@dataclass(frozen=True)
class TimersGen(GeneratedEnv):
    """The full environment with every switch's intended ``timers bgp`` replaced (a
    stand-in for an intent change such as 9 -> 12 s; test-only)."""

    timers: tuple[int, int] = (3, 9)

    def candidate_frr(self, device: str) -> str:
        k, h = self.timers
        return super().candidate_frr(device).replace(TIMERS_LINE, f" timers bgp {k} {h}\n")


def gen_with_timers(keepalive: int, hold: int, gen: GeneratedEnv | None = None) -> TimersGen:
    base = gen or full_gen()
    data = {f.name: getattr(base, f.name) for f in fields(GeneratedEnv)}
    return TimersGen(**data, timers=(keepalive, hold))


@dataclass
class Session:
    peer_ip: str
    peer_device: str
    remote_as: int
    state: str = "Established"
    conns: int = 1
    hold_ms: int = 180000


@dataclass
class SimDevice:
    name: str
    asn: int
    config_db: dict[str, Any]
    frr: FrrOwnedConfig
    sessions: dict[str, Session]
    saved_config_db: dict[str, Any] = field(default_factory=dict)
    saved_frr: str = ""
    files: dict[str, str] = field(default_factory=dict)
    checkpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    log: list[tuple[str, ...]] = field(default_factory=list)
    # Slice G fault modelling
    oper_down: set[str] = field(default_factory=set)  # ports whose carrier is lost
    unreachable: bool = False

    # ---------------------------------------------------------------- frr model
    def hold_s(self) -> int:
        if self.frr.bgp is not None:
            for line in self.frr.bgp.global_lines:
                if m := _TIMERS_RE.match(line):
                    return int(m.group(2))
        return 180

    def render_frr(self) -> str:
        out = [
            "Building configuration...",
            "",
            "Current configuration:",
            "!",
            "frr version 10.4.1",
            "frr defaults traditional",
            f"hostname {self.name}",
            "!",
        ]
        out += [line for _, line in sorted(self.frr.prefix_lists.items())]
        out.append("!")
        for _, e in sorted(self.frr.route_maps.items()):
            out += [e.header, *(f" {b}" for b in e.body), "exit", "!"]
        if self.frr.bgp is not None:
            b = self.frr.bgp
            out += [f"router bgp {b.asn}", *(f" {g}" for g in b.global_lines), " !"]
            for af, lines in b.address_families.items():
                out += [f" address-family {af}", *(f"  {x}" for x in lines), " exit-address-family"]
            out += ["exit", "!"]
        out += ["ip nht resolve-via-default", "!", "end"]
        return "\n".join(out) + "\n"

    def apply_delta(self, text: str) -> None:
        """Apply the subset of vtysh config lines the pipeline emits in tests."""
        pls = dict(self.frr.prefix_lists)
        rms = dict(self.frr.route_maps)
        bgp = self.frr.bgp
        g = list(bgp.global_lines) if bgp else []
        afs = {k: list(v) for k, v in bgp.address_families.items()} if bgp else {}
        in_bgp, af = False, None
        for raw in text.splitlines():
            s = raw.strip()
            if not s:
                continue
            if not raw.startswith(" "):
                in_bgp = s.startswith("router bgp ")
                if s.startswith("no ip prefix-list "):
                    m = re.match(r"^no ip prefix-list (\S+) seq (\d+) ", s)
                    assert m is not None
                    pls.pop((m.group(1), int(m.group(2))), None)
                elif s.startswith("ip prefix-list "):
                    m = re.match(r"^ip prefix-list (\S+) seq (\d+) ", s)
                    assert m is not None
                    pls[(m.group(1), int(m.group(2)))] = s
                elif s in ("exit", "end") or in_bgp:
                    continue
                else:
                    raise TransportError(f"sim vtysh: unsupported top-level line {s!r}")
                continue
            if not in_bgp:
                raise TransportError(f"sim vtysh: unsupported body line {s!r}")
            if s.startswith("address-family "):
                af = s.removeprefix("address-family ")
                afs.setdefault(af, [])
                continue
            if s == "exit-address-family":
                af = None
                continue
            target = afs[af] if af else g
            if s.startswith("no "):
                line = s[3:]
                if line in target:
                    target.remove(line)
            elif s not in target:
                target.append(s)
        from netops360.sonic.frr_config import BgpInstance

        new_bgp = (
            BgpInstance(bgp.asn, tuple(g), {k: tuple(v) for k, v in afs.items()}) if bgp else None
        )
        self.frr = FrrOwnedConfig(pls, rms, new_bgp, ())

    # ---------------------------------------------------------------- views
    def neighbors_json(self) -> str:
        out = {}
        for ip, s in self.sessions.items():
            out[ip] = {
                "remoteAs": s.remote_as,
                "bgpState": s.state,
                "bgpTimerHoldTimeMsecs": s.hold_ms,
                "bgpTimerConfiguredHoldTimeMsecs": self.hold_s() * 1000,
                "bgpTimerKeepAliveIntervalMsecs": s.hold_ms // 3,
                "bgpTimerConfiguredKeepAliveIntervalMsecs": self.hold_s() * 1000 // 3,
                "connectionsEstablished": s.conns,
                "bgpTimerUpEstablishedEpoch": 1795932840 + s.conns,
            }
        return json.dumps(out)

    def summary_json(self) -> str:
        peers = {
            ip: {
                "remoteAs": s.remote_as,
                "localAs": self.asn,
                "state": s.state,
                "pfxRcd": 5 if s.state == "Established" else 0,
                "pfxSnt": 5,
                "desc": s.peer_device,
            }
            for ip, s in self.sessions.items()
        }
        return json.dumps({"as": self.asn, "peers": peers})


class SimFabric:
    """All switches of the generated full environment, pre-ADR-0015 (no timers).

    ``deployed``: running config == intent. ``initial_timers``: running config == intent
    except that every switch runs ``timers bgp K H`` (sessions negotiated at H).

    Hold-time model (FRR/RFC 4271): the negotiated hold is min(local configured, peer
    configured), fixed when the session establishes; changing ``timers bgp`` does not
    touch an Established session. It renegotiates only on ``clear bgp`` or when the
    session comes back up after going down.
    """

    def __init__(
        self,
        gen: GeneratedEnv | None = None,
        *,
        deployed: bool = False,
        initial_timers: tuple[int, int] | None = None,
    ) -> None:
        self.gen = gen or full_gen()
        self.lock = threading.RLock()
        # (device, "argv0 argv1") -> hook(argv), run before the command is handled
        self.block: dict[tuple[str, str], Callable[[tuple[str, ...]], None]] = {}
        self.devices: dict[str, SimDevice] = {}
        self.proto_down: set[tuple[str, str]] = set()
        # every 'clear bgp' with the leaf's other uplinks' states at that moment
        self.clears: list[dict[str, Any]] = []
        for d in self.gen.switches():
            cand = self.gen.candidate_frr(d.name)
            if initial_timers is not None:
                k, h = initial_timers
                text = re.sub(r"(?m)^ timers bgp \d+ \d+$", f" timers bgp {k} {h}", cand)
                hold_ms = h * 1000
            elif deployed:
                text = cand
                hold_ms = 1000 * (_hold_of(cand) or 180)
            else:
                text = cand.replace(TIMERS_LINE, "")
                hold_ms = 180000
            sessions = {
                p["peer_ip"]: Session(
                    p["peer_ip"],
                    p["peer_device"],
                    int(p["peer_asn"]),
                    hold_ms=hold_ms,
                )
                for p in self.gen.expectations["bgp"]["devices"][d.name]["peers"]
            }
            cfg = copy.deepcopy(self.gen.candidate_config_db(d.name))
            dev = SimDevice(d.name, int(d.asn or 0), cfg, parse_frr_config(text), sessions)
            dev.saved_config_db = copy.deepcopy(cfg)
            dev.saved_frr = dev.render_frr()
            self.devices[d.name] = dev

    # ---------------------------------------------------------------- Slice G faults
    def port_admin(self, device: str, port: str) -> str:
        return str(self.devices[device].config_db.get("PORT", {}).get(port, {}).get("admin_status"))

    def link_up(self, device: str, peer_device: str) -> bool:
        """Carrier/admin model: up iff both ends admin up and neither end lost carrier."""
        for a, b in ((device, peer_device), (peer_device, device)):
            dev = self.gen.devices[a]
            port = next(i.port for i in dev.interfaces if i.peer_device == b)
            if self.port_admin(a, port) != "up" or port in self.devices[a].oper_down:
                return False
        return True

    def refresh(self) -> None:
        """Recompute session states after a port/carrier change (protocol-down sticks
        until 'clear bgp')."""
        for name, dev in self.devices.items():
            for s in dev.sessions.values():
                up = self.link_up(name, s.peer_device) and (name, s.peer_ip) not in self.proto_down
                if up and s.state != "Established":
                    s.conns += 1  # re-established: OPEN renegotiates the hold time
                    s.hold_ms = 1000 * min(dev.hold_s(), self.devices[s.peer_device].hold_s())
                s.state = "Established" if up else "Active"

    def protocol_down(self, device: str, peer_device: str) -> None:
        for a, b in ((device, peer_device), (peer_device, device)):
            for s in self.devices[a].sessions.values():
                if s.peer_device == b:
                    self.proto_down.add((a, s.peer_ip))
        self.refresh()

    def transport(self, gen: GeneratedEnv, device: str) -> Any:
        if device in self.devices:
            return SimTransport(self, device)
        return SimHostTransport(device)

    def clear(self, device: str, peer_ip: str) -> None:
        dev = self.devices[device]
        s = dev.sessions[peer_ip]
        peer = self.devices[s.peer_device]
        leaf = device if device.startswith("leaf") else s.peer_device
        spine = s.peer_device if leaf == device else device
        self.clears.append(
            {
                "issuer": device,
                "peer_device": s.peer_device,
                "leaf": leaf,
                "leaf_other_uplinks_established": [
                    o.state == "Established"
                    for o in self.devices[leaf].sessions.values()
                    if o.peer_device != spine
                ],
                "negotiated_before_ms": s.hold_ms,
            }
        )
        self.proto_down.discard((device, peer_ip))
        for ps in peer.sessions.values():
            if ps.peer_device == device:
                self.proto_down.discard((s.peer_device, ps.peer_ip))
        self.refresh()
        hold = 1000 * min(dev.hold_s(), peer.hold_s())
        s.conns += 1
        s.hold_ms = hold
        for ps in peer.sessions.values():
            if ps.peer_device == device:
                ps.conns += 1
                ps.hold_ms = hold

    def holds(self) -> dict[str, dict[str, int]]:
        return {n: {ip: s.hold_ms for ip, s in d.sessions.items()} for n, d in self.devices.items()}

    def writes(self, device: str) -> list[tuple[str, ...]]:
        return [c for c in self.devices[device].log if _is_sim_write(c)]


def _hold_of(frr_text: str) -> int | None:
    for line in frr_text.splitlines():
        if m := _TIMERS_RE.match(line.strip()):
            return int(m.group(2))
    return None


def _is_sim_write(argv: tuple[str, ...]) -> bool:
    from netops360.deployment.fencing import is_write

    return is_write(argv)


class SimTransport:
    def __init__(self, fabric: SimFabric, device: str) -> None:
        self.fabric = fabric
        self.dev = fabric.devices[device]
        self._identity = TransportIdentity("mock", device, f"sim-{device}")

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="mock")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        a = tuple(str(x) for x in argv)
        hook = self.fabric.block.get((self.dev.name, " ".join(a[:2])))
        if hook is not None:
            hook(a)
        if self.dev.unreachable:
            raise TransportError(f"SimTransport({self.dev.name}): container not running")
        with self.fabric.lock:
            self.dev.log.append(a)
            rc, out = self._handle(a, stdin)
        return CommandResult(a, rc, out, "")

    def _handle(self, a: tuple[str, ...], stdin: str | None) -> tuple[int, str]:  # noqa: PLR0911
        d = self.dev
        if a == ("sonic-cfggen", "-d", "--print-data"):
            return 0, json.dumps(d.config_db)
        if a == ("cat", "/etc/sonic/config_db.json"):
            return 0, json.dumps(d.saved_config_db)
        if a == ("cat", "/etc/frr/frr.conf"):
            return 0, d.saved_frr
        if a == ("cat", "/etc/sonic/sonic_version.yml"):
            return 0, fixture_text("sonic_version.yml")
        if a == ("sha256sum", "/etc/sonic/config_db.json", "/etc/frr/frr.conf"):
            h1 = hashlib.sha256(json.dumps(d.saved_config_db).encode()).hexdigest()
            h2 = hashlib.sha256(d.saved_frr.encode()).hexdigest()
            return 0, f"{h1}  /etc/sonic/config_db.json\n{h2}  /etc/frr/frr.conf\n"
        if a == ("vtysh", "-c", "show running-config"):
            return 0, d.render_frr()
        if a == ("vtysh", "-c", "show bgp neighbors json"):
            return 0, d.neighbors_json()
        if a == ("vtysh", "-c", "show bgp ipv4 unicast summary json"):
            return 0, d.summary_json()
        if a == ("vtysh", "-c", "write memory"):
            d.saved_frr = d.render_frr()
            return 0, ""
        if a[:2] == ("vtysh", "-c") and a[2].startswith("clear bgp ipv4 unicast "):
            self.fabric.clear(d.name, a[2].rsplit(" ", 1)[1])
            return 0, ""
        if a[:2] == ("vtysh", "-f"):
            d.apply_delta(d.files[a[2]])
            return 0, ""
        if a[:2] == ("mkdir", "-p"):
            return 0, ""
        if a[0] == "tee":
            d.files[a[1]] = stdin or ""
            return 0, stdin or ""
        if a == ("config", "list-checkpoints"):
            return 0, json.dumps(sorted(d.checkpoints))
        if a[:2] == ("config", "checkpoint"):
            d.checkpoints[a[2]] = copy.deepcopy(d.config_db)
            return 0, ""
        if a[:2] == ("config", "rollback"):
            if a[2] not in d.checkpoints:
                return 1, "checkpoint not found"
            d.config_db = copy.deepcopy(d.checkpoints[a[2]])
            return 0, ""
        if a[:2] == ("config", "delete-checkpoint"):
            d.checkpoints.pop(a[2], None)
            return 0, ""
        if a == ("config", "save", "-y"):
            d.saved_config_db = copy.deepcopy(d.config_db)
            return 0, ""
        if a == ("supervisorctl", "status"):
            svcs = (*_SIM_SERVICES, "gcu-ready")
            return 0, "\n".join(f"{x:<24} RUNNING   pid 10, uptime 1:00:00" for x in svcs) + "\n"
        if a == ("ps", "-eo", "args"):
            return 0, "COMMAND\n/usr/lib/frr/bgpd -A 127.0.0.1\n/usr/lib/frr/zebra\n"
        if a == ("config", "apply-patch", "--help"):
            return 0, "Usage: config apply-patch [OPTIONS] PATCH_FILE_PATH"
        if a[:3] == ("config", "apply-patch", "-d"):
            json.loads(d.files[a[3]])
            return 0, ""
        if a[:2] == ("config", "apply-patch") and len(a) == 3:
            _apply_json_patch(d.config_db, json.loads(d.files[a[2]]))
            self.fabric.refresh()
            return 0, ""
        if a[:4] == ("redis-cli", "-n", "0", "HGETALL") and a[4].startswith("PORT_TABLE:"):
            port = a[4].split(":", 1)[1]
            admin = self.fabric.port_admin(d.name, port)
            peer = next(
                (
                    i.peer_device
                    for i in self.fabric.gen.devices[d.name].interfaces
                    if i.port == port
                ),
                None,
            )
            carrier = port not in d.oper_down and (
                peer is None
                or peer not in self.fabric.devices
                or all(
                    p not in self.fabric.devices[peer].oper_down
                    for p in [
                        i.port
                        for i in self.fabric.gen.devices[peer].interfaces
                        if i.peer_device == d.name
                    ]
                )
            )
            oper = "up" if admin == "up" and carrier else "down"
            return 0, f"admin_status\n{admin}\noper_status\n{oper}\n"
        if a == ("redis-cli", "-n", "4", "KEYS", "PORT|*"):
            return 0, "\n".join(f"PORT|{p}" for p in sorted(d.config_db.get("PORT", {}))) + "\n"
        if a == ("redis-cli", "-n", "0", "KEYS", "PORT_TABLE:PortInitDone"):
            return 0, "PORT_TABLE:PortInitDone\n"
        if a == ("sonic-cfggen", "-d", "--var-json", "FEATURE"):
            return 0, json.dumps({"bgp": {"state": "enabled"}, "teamd": {"state": "enabled"}})
        raise TransportError(f"SimTransport({d.name}): unmodelled command {a}")


class SimHostTransport:
    def __init__(self, device: str) -> None:
        self._identity = TransportIdentity("mock", device, f"sim-{device}")

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=False, platform="mock")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        raise TransportError(f"SimHostTransport({self._identity.device}): hosts are not simulated")


_SIM_SERVICES = (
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


def _apply_json_patch(doc: dict[str, Any], ops: list[dict[str, Any]]) -> None:
    """Minimal RFC 6902 add/replace/remove for the paths GCU patches use in tests."""
    for op in ops:
        parts = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].split("/")[1:]]
        cur: Any = doc
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        if op["op"] in ("add", "replace"):
            cur[parts[-1]] = copy.deepcopy(op["value"])
        elif op["op"] == "remove":
            cur.pop(parts[-1], None)
        else:
            raise TransportError(f"sim apply-patch: unsupported op {op['op']}")


def sleep_briefly(seconds: float) -> None:
    time.sleep(min(seconds, 0.001))
