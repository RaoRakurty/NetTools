"""Current-state snapshot (ADR-0012): managed CONFIG_DB scope + owned FRR constructs.

The snapshot digest is what binds an approval to the device state it was
reviewed against: any change to the managed CONFIG_DB scope or to an owned FRR
construct (prefix-lists, route-maps, the default ``router bgp``) between plan
and execution changes the digest and makes the job STALE. Operational state
(counters, uptimes, negotiated timers) is deliberately excluded so the digest
is stable while nothing is configured.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from netops360.lab.generated import GeneratedEnv
from netops360.planning.models import sha256_of
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import managed_view, used_ports
from netops360.sonic.frr_config import FrrOwnedConfig, parse_frr_config


def owned_frr_canonical(cfg: FrrOwnedConfig) -> dict[str, Any]:
    bgp = None
    if cfg.bgp is not None:
        bgp = {
            "asn": cfg.bgp.asn,
            "global": list(cfg.bgp.global_lines),
            "address_families": {k: list(v) for k, v in sorted(cfg.bgp.address_families.items())},
        }
    return {
        "prefix_lists": {f"{n}|{seq}": line for (n, seq), line in sorted(cfg.prefix_lists.items())},
        "route_maps": {
            f"{n}|{seq}": {"action": e.action, "body": list(e.body)}
            for (n, seq), e in sorted(cfg.route_maps.items())
        },
        "bgp": bgp,
        "unsupported": list(cfg.unsupported),
    }


@dataclass(frozen=True)
class DeviceState:
    """Raw reads of one device taken once and reused for diff and snapshot."""

    device: str
    config_db: dict[str, Any]
    frr_text: str

    def snapshot(self, gen: GeneratedEnv) -> dict[str, Any]:
        ports = used_ports(gen.candidate_config_db(self.device))
        return {
            "config_db_managed": managed_view(self.config_db, ports),
            "frr_owned": owned_frr_canonical(parse_frr_config(self.frr_text)),
        }

    def digest(self, gen: GeneratedEnv) -> str:
        return sha256_of(self.snapshot(gen))


def read_state(client: SonicClient) -> DeviceState:
    return DeviceState(client.device, client.config_db(), client.frr_running_config())


def combined_digest(per_device: dict[str, str]) -> str:
    return sha256_of(dict(sorted(per_device.items())))


def snapshot_digests(
    gen: GeneratedEnv, switches: dict[str, SonicClient], targets: list[str]
) -> tuple[dict[str, str], dict[str, DeviceState]]:
    states = {t: read_state(switches[t]) for t in sorted(targets)}
    return {t: s.digest(gen) for t, s in states.items()}, states
