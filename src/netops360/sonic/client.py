"""SonicClient: capability discovery and structured reads for one SONiC node.

Platform-aware: the platform is the transport's (``sonic-vs`` via docker exec, or
``sonic-vm`` via SSH wrapped in :class:`netops360.transports.sonic_vm.SonicVmTransport`,
which rewrites the canonical commands below into their full-image variants). The
reads themselves are identical on both platforms.

Only data sources OBSERVED on docker-sonic-vs 202511 build 1290417 are used:
``/etc/sonic/sonic_version.yml``, ``sonic-cfggen -d --print-data``, read-only
``redis-cli`` (APPL_DB=0, ASIC_DB=1, CONFIG_DB=4, STATE_DB=6), ``vtysh -c ...
json``, iproute2 ``ip -j`` and ``supervisorctl status``. SONiC ``show`` commands
shell out to sudo, which the image lacks, so they are never used.

All methods here are reads. Writes live in netops360.sonic.apply.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from netops360.errors import CapabilityError, CommandError, ReadinessError, TransportError
from netops360.sonic.parsers import (
    ASIC_ROUTE_PREFIX,
    AsicRoute,
    BgpNeighbor,
    BgpPeer,
    InterfaceAddr,
    RouteView,
    SonicVersion,
    appl_db_route_key,
    asic_route_key_index,
    asic_route_prefixes,
    map_clab_to_sonic,
    parse_appl_db_route,
    parse_bgp_neighbors,
    parse_bgp_summary,
    parse_frr_route,
    parse_ip_j_addr,
    parse_json,
    parse_kernel_route,
    parse_lanemap,
    parse_redis_hgetall,
    parse_redis_keys,
    parse_route_get,
    parse_sha256sum,
    parse_sonic_version,
    parse_supervisorctl_status,
    resolve_asic_route,
)
from netops360.transports.base import Transport

APPL_DB, ASIC_DB, CONFIG_DB, STATE_DB = "0", "1", "4", "6"

# Pinned image identity (docs/environment.md, ADR-0006). Anything else fails closed.
PINNED_IDENTITY: dict[str, Any] = {
    "branch": "202511",
    "build_number": 1290417,
    "commit_id": "199608ef8",
    "asic_type": "vs",
}
SAVED_CONFIG_DB = "/etc/sonic/config_db.json"
SAVED_FRR_CONF = "/etc/frr/frr.conf"
VERSION_FILE = "/etc/sonic/sonic_version.yml"
LANEMAP_FILE = "/usr/share/sonic/hwsku/lanemap.ini"
READY_SERVICES = ("orchagent", "intfmgrd", "portmgrd")
BGP_CFG_DAEMONS = ("bgpcfgd", "frrcfgd")
SONIC_VM = "sonic-vm"
# Native-FRR single-writer mode on the full image (ADR-0007): FRR config is not
# generated from CONFIG_DB and lives in one integrated /etc/frr/frr.conf.
OWNED_ROUTING_MODE = "split-unified"
# supervisorctl exits 3 when some programs are not RUNNING; output is still valid.
_SUPERVISOR_OK_RC = (0, 3)


@dataclass(frozen=True)
class Capabilities:
    platform: str
    version: SonicVersion
    routing_config_mode: str
    bgp_config_daemons: tuple[str, ...]
    bgp_owner: str
    gcu_available: bool
    gnmi_present: bool
    hwsku: str
    notes: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "version": self.version.as_dict(),
            "routing_config_mode": self.routing_config_mode,
            "bgp_config_daemons": list(self.bgp_config_daemons),
            "bgp_owner": self.bgp_owner,
            "gcu_available": self.gcu_available,
            "gnmi_present": self.gnmi_present,
            "hwsku": self.hwsku,
            "notes": list(self.notes),
        }


class SonicClient:
    def __init__(
        self,
        transport: Transport,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.transport = transport
        self._sleep = sleep
        self._clock = clock

    @property
    def device(self) -> str:
        return self.transport.identity.device

    @property
    def platform(self) -> str:
        """``sonic-vm`` when the transport says so; everything else is treated as sonic-vs."""
        return SONIC_VM if self.transport.capabilities.platform == SONIC_VM else "sonic-vs"

    @property
    def is_vm(self) -> bool:
        return self.platform == SONIC_VM

    def _out(self, argv: list[str], *, ok_rc: tuple[int, ...] = (0,), timeout: float = 60) -> str:
        res = self.transport.run(argv, timeout=timeout)
        if res.returncode not in ok_rc:
            res.check()
        return res.stdout

    # ------------------------------------------------------------------ discovery

    def version(self) -> SonicVersion:
        return parse_sonic_version(self._out(["cat", VERSION_FILE]))

    def verify_identity(self) -> SonicVersion:
        """Fail closed unless this node runs the pinned community SONiC build."""
        v = self.version()
        got = {k: getattr(v, k) for k in PINNED_IDENTITY}
        if got != PINNED_IDENTITY:
            raise CapabilityError(
                f"{self.device}: SONiC identity {got} != pinned {PINNED_IDENTITY}"
            )
        return v

    def process_args(self) -> list[str]:
        return self._out(["ps", "-eo", "args"]).splitlines()[1:]

    def bgp_config_daemons(self) -> tuple[str, ...]:
        procs = self.process_args()
        return tuple(d for d in BGP_CFG_DAEMONS if any(d in p for p in procs))

    def gcu_available(self) -> bool:
        return self.transport.run(["config", "apply-patch", "--help"], timeout=90).ok

    def device_metadata(self) -> dict[str, Any]:
        meta = self.config_db().get("DEVICE_METADATA", {}).get("localhost", {})
        return dict(meta) if isinstance(meta, dict) else {}

    def gnmi_present(self) -> bool:
        # `which` exits 1 when none is found (observed: both absent on this image).
        if self.transport.run(["which", "gnmi_server", "telemetry"]).ok:
            return True
        return any("gnmi" in p or "telemetry" in p for p in self.process_args())

    def discover(self) -> Capabilities:
        version = self.version()
        meta = self.device_metadata()
        daemons = self.bgp_config_daemons()
        if self.is_vm:
            platform = SONIC_VM
        else:
            platform = "sonic-vs" if version.asic_type == "vs" else f"sonic-{version.asic_type}"
        owner = (
            "netops360 (FRR via vtysh)" if not daemons else f"CONFLICT: {','.join(daemons)} present"
        )
        if self.is_vm:
            notes: tuple[str, ...] = (
                "full SONiC image: commands via sonic-vm variants (sudo config, per-container "
                "supervisorctl, bgp-container vtysh)",
                f"single BGP writer needs docker_routing_config_mode={OWNED_ROUTING_MODE}, "
                "empty CONFIG_DB BGP peer tables and bgpcfgd stopped",
            )
        else:
            notes = (
                "show commands unusable (no sudo in image)",
                "CONFIG_DB BGP tables inert (no bgpcfgd/frrcfgd)",
            )
        return Capabilities(
            platform=platform,
            version=version,
            routing_config_mode=str(meta.get("docker_routing_config_mode", "unset")),
            bgp_config_daemons=daemons,
            bgp_owner=owner,
            gcu_available=self.gcu_available(),
            gnmi_present=self.gnmi_present(),
            hwsku=str(meta.get("hwsku", "unknown")),
            notes=notes,
        )

    # ------------------------------------------------------------------ reads

    def services(self) -> dict[str, str]:
        return parse_supervisorctl_status(
            self._out(["supervisorctl", "status"], ok_rc=_SUPERVISOR_OK_RC)
        )

    def config_db(self) -> dict[str, Any]:
        data = parse_json(self._out(["sonic-cfggen", "-d", "--print-data"]), "CONFIG_DB")
        if not isinstance(data, dict):
            raise CommandError("CONFIG_DB dump is not an object")
        return data

    def saved_config_db(self) -> dict[str, Any]:
        data = parse_json(self._out(["cat", SAVED_CONFIG_DB]), "saved config_db.json")
        if not isinstance(data, dict):
            raise CommandError("saved config_db.json is not an object")
        return data

    def redis_hgetall(self, db: str, key: str) -> dict[str, str]:
        return parse_redis_hgetall(self._out(["redis-cli", "-n", db, "HGETALL", key]))

    def redis_keys(self, db: str, pattern: str) -> list[str]:
        return parse_redis_keys(self._out(["redis-cli", "-n", db, "KEYS", pattern]))

    def lanemap(self) -> dict[str, tuple[int, ...]]:
        return parse_lanemap(self._out(["cat", LANEMAP_FILE]))

    def interface_mapping(self) -> dict[str, str]:
        """Observed {ethN: EthernetX} via lanemap.ini lanes == CONFIG_DB PORT lanes."""
        return map_clab_to_sonic(self.lanemap(), self.config_db())

    def addresses(self) -> list[InterfaceAddr]:
        return parse_ip_j_addr(self._out(["ip", "-j", "addr"]))

    def port_oper_status(self, port: str) -> dict[str, str]:
        f = self.redis_hgetall(APPL_DB, f"PORT_TABLE:{port}")
        return {"admin_status": f.get("admin_status", ""), "oper_status": f.get("oper_status", "")}

    def bgp_summary(self) -> dict[str, BgpPeer]:
        return parse_bgp_summary(self._out(["vtysh", "-c", "show bgp ipv4 unicast summary json"]))

    def bgp_neighbors(self) -> dict[str, BgpNeighbor]:
        return parse_bgp_neighbors(self._out(["vtysh", "-c", "show bgp neighbors json"]))

    def frr_running_config(self) -> str:
        return self._out(["vtysh", "-c", "show running-config"])

    def saved_frr_config(self) -> str:
        return self._out(["cat", SAVED_FRR_CONF])

    def frr_route(self, prefix: str) -> RouteView | None:
        return parse_frr_route(self._out(["vtysh", "-c", f"show ip route {prefix} json"]), prefix)

    def kernel_route(self, prefix: str) -> RouteView | None:
        return parse_kernel_route(self._out(["ip", "-j", "route", "show", prefix]), prefix)

    def appl_db_route(self, prefix: str) -> RouteView | None:
        return parse_appl_db_route(self.redis_hgetall(APPL_DB, appl_db_route_key(prefix)), prefix)

    def asic_db_route_prefixes(self) -> set[str]:
        return asic_route_prefixes(
            self.redis_keys(ASIC_DB, "ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*")
        )

    def route_get(self, dst: str, src: str, iif: str) -> tuple[str, str]:
        """Kernel's ECMP choice for one flow (gateway, dev); a lookup, nothing is sent."""
        argv = ["ip", "-j", "route", "get", dst, "from", src, "iif", iif]
        return parse_route_get(self._out(argv))

    def asic_db_routes(self, prefixes: list[str]) -> dict[str, AsicRoute]:
        """Read-only ASIC_DB walk: route entry -> NEXT_HOP / NEXT_HOP_GROUP (+ members)."""
        index = asic_route_key_index(self.redis_keys(ASIC_DB, f"{ASIC_ROUTE_PREFIX}*"))
        objects = {
            k: self.redis_hgetall(ASIC_DB, k)
            for k in self.redis_keys(ASIC_DB, "ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP*")
        }
        out: dict[str, AsicRoute] = {}
        for prefix in prefixes:
            key = index.get(prefix)
            fields = self.redis_hgetall(ASIC_DB, key) if key is not None else None
            out[prefix] = resolve_asic_route(prefix, fields, objects)
        return out

    def saved_file_digests(self) -> dict[str, str]:
        return parse_sha256sum(self._out(["sha256sum", SAVED_CONFIG_DB, SAVED_FRR_CONF]))

    # ------------------------------------------------------------------ readiness

    def unrendered_features(self) -> list[str]:
        """FEATURE entries whose ``state`` is still a Jinja template.

        A freshly booted node starts with templated FEATURE states (observed on
        sonic-vm 202511: ``FEATURE|teamd|state`` = ``{% if not
        DEVICE_RUNTIME_METADATA['ETHERNET_PORTS_PRESENT'] %}...``) that SONiC's
        feature daemon renders shortly after boot. A ``config save`` in that window
        is overwritten in running CONFIG_DB a moment later, so the persist
        postcondition (saved == running) fails. Read via ``sonic-cfggen -d
        --var-json FEATURE`` (verified on sonic-vs and sonic-vm 202511).
        """
        data = parse_json(self._out(["sonic-cfggen", "-d", "--var-json", "FEATURE"]), "FEATURE")
        if not isinstance(data, dict):
            raise CommandError("FEATURE table is not an object")
        return sorted(
            name
            for name, fields in data.items()
            if isinstance(fields, dict) and "{%" in str(fields.get("state", ""))
        )

    def readiness(self, expected_ports: list[str]) -> dict[str, Any]:
        """One readiness probe (no waiting). ``ready`` is True when writes are safe."""
        services = self.services()
        ports = {k.split("|", 1)[1] for k in self.redis_keys(CONFIG_DB, "PORT|*")}
        init_done = bool(self.redis_keys(APPL_DB, "PORT_TABLE:PortInitDone"))
        missing_ports = sorted(set(expected_ports) - ports)
        not_running = [s for s in READY_SERVICES if services.get(s) != "RUNNING"]
        unrendered = self.unrendered_features()
        return {
            "ready": not missing_ports and init_done and not not_running and not unrendered,
            "missing_ports": missing_ports,
            "port_init_done": init_done,
            "services_not_running": not_running,
            "features_unrendered": unrendered,
        }

    def wait_ready(
        self,
        expected_ports: list[str],
        *,
        timeout_s: float = 240,
        interval_s: float = 3,
        settle_s: float = 10,
    ) -> dict[str, Any]:
        """Poll :meth:`readiness` (safe reads only), then settle before any write.

        The settle period exists because GCU applied ~5 s after ports appeared
        returned rc=2 at "verifying patch updates" although the change landed
        (observed in probe gcu2-sa.txt).
        """
        deadline = self._clock() + timeout_s
        last: dict[str, Any] = {}
        while True:
            try:
                last = self.readiness(expected_ports)
            except (CommandError, TransportError) as exc:  # redis/supervisor/sshd not up yet
                last = {"ready": False, "error": str(exc)}
            if last["ready"]:
                self._sleep(settle_s)
                return last
            if self._clock() >= deadline:
                raise ReadinessError(f"{self.device} not ready after {timeout_s:.0f}s: {last}")
            self._sleep(interval_s)
