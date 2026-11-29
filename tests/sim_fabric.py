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
from dataclasses import dataclass, field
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
    """All switches of the generated full environment, pre-ADR-0015 (no timers)."""

    def __init__(self, gen: GeneratedEnv | None = None, *, deployed: bool = False) -> None:
        self.gen = gen or full_gen()
        self.lock = threading.RLock()
        # (device, "argv0 argv1") -> hook(argv), run before the command is handled
        self.block: dict[tuple[str, str], Callable[[tuple[str, ...]], None]] = {}
        self.devices: dict[str, SimDevice] = {}
        for d in self.gen.switches():
            cand = self.gen.candidate_frr(d.name)
            text = cand if deployed else cand.replace(TIMERS_LINE, "")
            sessions = {
                p["peer_ip"]: Session(
                    p["peer_ip"],
                    p["peer_device"],
                    int(p["peer_asn"]),
                    hold_ms=9000 if deployed else 180000,
                )
                for p in self.gen.expectations["bgp"]["devices"][d.name]["peers"]
            }
            cfg = copy.deepcopy(self.gen.candidate_config_db(d.name))
            dev = SimDevice(d.name, int(d.asn or 0), cfg, parse_frr_config(text), sessions)
            dev.saved_config_db = copy.deepcopy(cfg)
            dev.saved_frr = dev.render_frr()
            self.devices[d.name] = dev

    def transport(self, gen: GeneratedEnv, device: str) -> Any:
        if device in self.devices:
            return SimTransport(self, device)
        return SimHostTransport(device)

    def clear(self, device: str, peer_ip: str) -> None:
        dev = self.devices[device]
        s = dev.sessions[peer_ip]
        peer = self.devices[s.peer_device]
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


def sleep_briefly(seconds: float) -> None:
    time.sleep(min(seconds, 0.001))
