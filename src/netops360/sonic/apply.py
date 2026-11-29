"""Writes to a SONiC node: GCU (CONFIG_DB), vtysh (FRR), persistence.

Commands are canonical (sonic-vs form); on sonic-vm the transport rewrites them
(:mod:`netops360.transports.sonic_vm`). The only platform-specific step is
:func:`ensure_single_bgp_writer` (sonic-vm: the full image ships bgpcfgd).

Rules (CLAUDE.md, docs/project_spec.md):
  * Every write is followed by a postcondition check that re-reads state.
  * Nonzero rc + postconditions met  -> APPLIED_WITH_WARNING (recorded).
  * Postconditions not met           -> RecoveryRequiredError. Never retried.
  * Empty diff                       -> NOOP (nothing is written).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from netops360.errors import (
    CommandError,
    NetOps360Error,
    ReadinessError,
    RecoveryRequiredError,
    TransportError,
)
from netops360.sonic.client import OWNED_ROUTING_MODE, SonicClient
from netops360.sonic.configdb import compute_patch, managed_view
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.transports.base import STAGING_DIR, put_file

NOOP, APPLIED, APPLIED_WITH_WARNING = "noop", "applied", "applied-with-warning"
GCU_TIMEOUT_S = 240.0
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")

# The image's start.sh hardcodes DEVICE_METADATA|localhost switch_type=switch,
# which violates the image's own YANG model, so every strict GCU patch fails
# until the field is removed. Upstream orchagent treats an absent switch_type
# as "switch" (sonic-swss orchagent main.cpp default), so removing it is
# behaviour-neutral. Applied once per container start; skipped when absent.
NORMALIZE_PATH = "/DEVICE_METADATA/localhost/switch_type"
NORMALIZE_PATCH = [{"op": "remove", "path": NORMALIZE_PATH}]

# sonic-vm single BGP writer (ADR-0007), OBSERVED on sonic-vm 202511 build 1290417
# (artifacts/evidence/full-gnmi-2026-11-29/):
#  * the factory DEVICE_METADATA has no docker_routing_config_mode (= separated:
#    docker_init.sh renders bgpd.conf from CONFIG_DB on every bgp container start);
#  * bgpcfgd runs in EVERY mode except frrcfgd's (supervisord.conf.j2) and has no
#    split-mode guard: in split-unified it still renders `router bgp <bgp_asn>` and
#    neighbors from CONFIG_DB BGP_NEIGHBOR (32 factory entries), and pushes
#    RM_SET_SRC from Loopback0 at start;
#  * GCU accepts docker_routing_config_mode=split-unified (YANG enum) and removing
#    BGP_NEIGHBOR; `systemctl restart bgp` re-runs docker_init.sh, which then writes
#    `service integrated-vtysh-config` and a minimal /etc/frr/frr.conf.
# So netops360 becomes the only writer by: split-unified + bgp_asn = intent ASN +
# no CONFIG_DB BGP peer tables (bgpcfgd's inputs; ADR-0007 keeps them empty) +
# restart bgp when the mode changed + stop bgpcfgd (runtime, verified).
ROUTING_MODE_PATH = "/DEVICE_METADATA/localhost/docker_routing_config_mode"
BGP_ASN_PATH = "/DEVICE_METADATA/localhost/bgp_asn"
BGP_PEER_TABLES = (
    "BGP_NEIGHBOR",
    "BGP_INTERNAL_NEIGHBOR",
    "BGP_MONITORS",
    "BGP_PEER_RANGE",
    "BGP_VOQ_CHASSIS_NEIGHBOR",
    "BGP_SENTINELS",
)
BGP_RESTART_TIMEOUT_S = 180.0


class DiffMismatchError(NetOps360Error):
    """The delta recomputed from live state at write time is not the approved one
    (ADR-0012 per-device diff binding). Raised BEFORE anything is staged or written."""

    def __init__(self, device: str, what: str, approved: Any, now: Any) -> None:
        super().__init__(
            f"{device}: {what} recomputed from live state differs from the approved plan diff"
        )
        self.device = device
        self.detail: dict[str, Any] = {"what": what, "approved": approved, "now": now}


def canonical(data: Any) -> str:
    """Canonical JSON used to compare an approved delta with a recomputed one."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _bind(device: str, what: str, now: Any, approved: Any | None) -> None:
    if approved is not None and canonical(now) != canonical(approved):
        raise DiffMismatchError(device, what, approved, now)


@dataclass
class StepOutcome:
    device: str
    step: str
    status: str
    detail: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "device": self.device,
            "step": self.step,
            "status": self.status,
            "detail": self.detail,
            "warnings": self.warnings,
        }


def _check_run_id(run_id: str) -> str:
    if _RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"invalid run id {run_id!r}")
    return run_id


def _settled(rc: int, met: bool, what: str, device: str, outcome: StepOutcome) -> StepOutcome:
    if not met:
        raise RecoveryRequiredError(
            f"{device}: {what} postconditions NOT met after write (rc={rc}); "
            "inspect the evidence bundle, then redeploy and re-apply intent"
        )
    if rc != 0:
        outcome.status = APPLIED_WITH_WARNING
        outcome.warnings.append(f"{what}: rc={rc} but postconditions verified by re-reading state")
    else:
        outcome.status = APPLIED
    return outcome


def start_bgpd(
    client: SonicClient,
    *,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 10,
) -> StepOutcome:
    """bgpd has autostart=false in the image's supervisord.conf; start it once."""
    out = StepOutcome(client.device, "start-bgpd", NOOP)
    if client.services().get("bgpd") == "RUNNING":
        return out
    if client.is_vm:  # systemd/supervisord autostart bgpd on the full image
        raise ReadinessError(f"{client.device}: bgpd not RUNNING on sonic-vm")
    res = client.transport.run(["supervisorctl", "start", "bgpd"])
    for _ in range(attempts):
        if client.services().get("bgpd") == "RUNNING":
            out.status = APPLIED if res.ok else APPLIED_WITH_WARNING
            if not res.ok:
                out.warnings.append(f"supervisorctl start rc={res.returncode}")
            return out
        sleep(1)
    raise ReadinessError(f"{client.device}: bgpd not RUNNING after supervisorctl start")


def single_writer_patch(running: dict[str, Any], candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """GCU ops that make CONFIG_DB hand BGP to netops360 on sonic-vm ([] = already so)."""
    meta = running.get("DEVICE_METADATA", {}).get("localhost", {})
    ops: list[dict[str, Any]] = []
    mode = meta.get("docker_routing_config_mode")
    if mode != OWNED_ROUTING_MODE:
        op = "add" if mode is None else "replace"
        ops.append({"op": op, "path": ROUTING_MODE_PATH, "value": OWNED_ROUTING_MODE})
    want_asn = candidate.get("DEVICE_METADATA", {}).get("localhost", {}).get("bgp_asn")
    if want_asn is not None and meta.get("bgp_asn") != str(want_asn):
        op = "add" if "bgp_asn" not in meta else "replace"
        ops.append({"op": op, "path": BGP_ASN_PATH, "value": str(want_asn)})
    for table in BGP_PEER_TABLES:
        if running.get(table):
            ops.append({"op": "remove", "path": f"/{table}"})
    return ops


def _bgp_container_ready(client: SonicClient) -> bool:
    try:
        svc = client.services()
        running = client.frr_running_config()
    except (CommandError, TransportError):
        return False
    return (
        all(svc.get(p) == "RUNNING" for p in ("zebra", "bgpd", "staticd"))
        and "service integrated-vtysh-config" in running.splitlines()
    )


def ensure_single_bgp_writer(
    client: SonicClient,
    candidate: dict[str, Any],
    run_id: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    restart_timeout_s: float = BGP_RESTART_TIMEOUT_S,
) -> StepOutcome:
    """sonic-vm only: make netops360 the single FRR writer (see BGP_PEER_TABLES note).

    Idempotent: NOOP when the mode, ASN and peer tables are already right and no
    BGP config daemon runs. Every write is verified by re-reading state.
    """
    out = StepOutcome(client.device, "bgp-single-writer", NOOP)
    if not client.is_vm:
        out.detail["skipped"] = f"platform {client.platform}: no BGP config daemon in image"
        return out
    rid = _check_run_id(run_id)
    running = client.config_db()
    meta = running.get("DEVICE_METADATA", {}).get("localhost", {})
    mode_before = meta.get("docker_routing_config_mode")
    out.detail["routing_mode_before"] = mode_before or "unset"
    patch = single_writer_patch(running, candidate)
    out.detail["patch"] = patch
    rc = 0
    if patch:
        path = f"{STAGING_DIR}/bgp-writer-{rid}.json"
        put_file(client.transport, path, json.dumps(patch, indent=1))
        client.transport.run(["config", "apply-patch", "-d", path], timeout=GCU_TIMEOUT_S).check()
        rc = client.transport.run(["config", "apply-patch", path], timeout=GCU_TIMEOUT_S).returncode
        remaining = single_writer_patch(client.config_db(), candidate)
        out.detail["remaining_after_apply"] = remaining
        if remaining:
            raise RecoveryRequiredError(
                f"{client.device}: single-writer CONFIG_DB patch not reflected (rc={rc}): "
                f"{remaining}"
            )
    if mode_before != OWNED_ROUTING_MODE:
        # docker_init.sh only reads the routing mode when the bgp container starts.
        client.transport.run(["systemctl", "reset-failed", "bgp"], timeout=60)
        t0 = clock()
        client.transport.run(["systemctl", "restart", "bgp"], timeout=GCU_TIMEOUT_S).check()
        while not _bgp_container_ready(client):
            if clock() - t0 > restart_timeout_s:
                raise RecoveryRequiredError(
                    f"{client.device}: bgp container not back in {OWNED_ROUTING_MODE} mode "
                    f"{restart_timeout_s:.0f}s after restart"
                )
            sleep(2)
        out.detail["bgp_restart_s"] = round(clock() - t0, 1)
    daemons = client.bgp_config_daemons()
    out.detail["bgp_config_daemons_before"] = list(daemons)
    for daemon in daemons:
        stop = client.transport.run(["supervisorctl", "stop", daemon], timeout=60)
        rc = max(rc, stop.returncode)
    after = client.bgp_config_daemons()
    out.detail["bgp_config_daemons_after"] = list(after)
    if after:
        raise RecoveryRequiredError(f"{client.device}: {after} still running after stop")
    if not patch and mode_before == OWNED_ROUTING_MODE and not daemons:
        return out
    return _settled(rc, True, "single BGP writer", client.device, out)


def normalize_switch_type(client: SonicClient, run_id: str) -> StepOutcome:
    out = StepOutcome(client.device, "gcu-normalize-switch-type", NOOP)
    meta = client.config_db().get("DEVICE_METADATA", {}).get("localhost", {})
    if "switch_type" not in meta:
        return out
    out.detail["removed_value"] = meta["switch_type"]
    path = f"{STAGING_DIR}/normalize-{_check_run_id(run_id)}.json"
    put_file(client.transport, path, json.dumps(NORMALIZE_PATCH))
    res = client.transport.run(
        ["config", "apply-patch", "-i", NORMALIZE_PATH, path], timeout=GCU_TIMEOUT_S
    )
    after = client.config_db().get("DEVICE_METADATA", {}).get("localhost", {})
    return _settled(res.returncode, "switch_type" not in after, "GCU normalize", client.device, out)


def apply_config_db(
    client: SonicClient,
    candidate: dict[str, Any],
    run_id: str,
    *,
    checkpoint: str | None = None,
    expected_patch: list[dict[str, Any]] | None = None,
) -> StepOutcome:
    """Diff candidate vs running (managed scope) and apply via strict GCU.

    ``checkpoint``: name of a GCU checkpoint the caller already took (change jobs take
    one per plan before any write); when None a ``netops360-pre-<run>`` checkpoint is
    taken here, after the dry run (bootstrap behaviour).
    ``expected_patch``: the approved patch (change jobs). The patch recomputed here must
    equal it canonically, else :class:`DiffMismatchError` before anything is written.
    """
    out = StepOutcome(client.device, "gcu-apply-config-db", NOOP)
    patch = compute_patch(client.config_db(), candidate)
    _bind(client.device, "CONFIG_DB patch", patch, expected_patch)
    out.detail["patch"] = patch
    if not patch:
        return out
    rid = _check_run_id(run_id)
    path = f"{STAGING_DIR}/configdb-{rid}.json"
    put_file(client.transport, path, json.dumps(patch, indent=1))
    # Dry run first: validates against YANG without writing. Failure = nothing written.
    client.transport.run(["config", "apply-patch", "-d", path], timeout=GCU_TIMEOUT_S).check()
    if checkpoint is None:
        checkpoint = f"netops360-pre-{rid}"
        client.transport.run(["config", "checkpoint", checkpoint], timeout=GCU_TIMEOUT_S).check()
    out.detail["checkpoint"] = checkpoint
    res = client.transport.run(["config", "apply-patch", path], timeout=GCU_TIMEOUT_S)
    remaining = compute_patch(client.config_db(), candidate)
    out.detail["remaining_after_apply"] = remaining
    return _settled(res.returncode, not remaining, "GCU apply", client.device, out)


def apply_frr(
    client: SonicClient,
    candidate_text: str,
    run_id: str,
    *,
    expected_delta: list[str] | None = None,
) -> StepOutcome:
    """Declarative apply of owned FRR constructs via ``vtysh -f`` (no frr-reload.py).

    ``expected_delta``: the approved delta (change jobs); see :func:`apply_config_db`.
    """
    out = StepOutcome(client.device, "frr-apply", NOOP)
    candidate = parse_frr_config(candidate_text)
    delta = compute_delta(parse_frr_config(client.frr_running_config()), candidate)
    _bind(client.device, "FRR delta", delta, expected_delta)
    out.detail["delta"] = delta
    if not delta:
        return out
    path = f"{STAGING_DIR}/frr-delta-{_check_run_id(run_id)}.conf"
    put_file(client.transport, path, "\n".join(delta) + "\n")
    res = client.transport.run(["vtysh", "-f", path], timeout=120)
    remaining = compute_delta(parse_frr_config(client.frr_running_config()), candidate)
    out.detail["remaining_after_apply"] = remaining
    return _settled(res.returncode, not remaining, "FRR apply", client.device, out)


def list_checkpoints(client: SonicClient) -> list[str]:
    res = client.transport.run(["config", "list-checkpoints"], timeout=GCU_TIMEOUT_S).check()
    data = json.loads(res.stdout or "[]")
    return [str(x) for x in data] if isinstance(data, list) else []


def take_checkpoint(client: SonicClient, name: str) -> StepOutcome:
    """GCU checkpoint of the whole CONFIG_DB (a file under /etc/sonic/checkpoints)."""
    out = StepOutcome(client.device, "gcu-checkpoint", APPLIED, {"name": _check_run_id(name)})
    res = client.transport.run(["config", "checkpoint", name], timeout=GCU_TIMEOUT_S)
    present = name in list_checkpoints(client)
    if not present:
        raise CommandError(f"{client.device}: checkpoint {name} not listed (rc={res.returncode})")
    if res.returncode != 0:
        out.status = APPLIED_WITH_WARNING
        out.warnings.append(f"checkpoint rc={res.returncode} but it is listed")
    return out


def delete_checkpoint(client: SonicClient, name: str) -> StepOutcome:
    out = StepOutcome(client.device, "gcu-delete-checkpoint", NOOP, {"name": _check_run_id(name)})
    if name not in list_checkpoints(client):
        return out
    res = client.transport.run(["config", "delete-checkpoint", name], timeout=GCU_TIMEOUT_S)
    out.status = APPLIED if res.ok else APPLIED_WITH_WARNING
    return out


def rollback_config_db(
    client: SonicClient, checkpoint: str, expected: dict[str, Any], ports: list[str]
) -> StepOutcome:
    """``config rollback <checkpoint>`` (GCU, minimum-disruption) + verify managed scope.

    ``expected`` is the full pre-change CONFIG_DB from the backup; success means the
    managed scope (for the candidate's ports) equals it again.
    """
    out = StepOutcome(client.device, "gcu-rollback", NOOP, {"checkpoint": checkpoint})
    want = managed_view(expected, ports)
    if managed_view(client.config_db(), ports) == want:
        out.detail["already_at_checkpoint_scope"] = True
    res = client.transport.run(["config", "rollback", checkpoint], timeout=GCU_TIMEOUT_S)
    met = managed_view(client.config_db(), ports) == want
    out.detail["rc"] = res.returncode
    return _settled(res.returncode, met, "GCU rollback", client.device, out)


def saved_matches_running(client: SonicClient) -> tuple[bool, bool]:
    """(CONFIG_DB saved == running, FRR owned constructs saved == running).

    A missing saved file (fresh node: /etc/frr/frr.conf does not exist) is a mismatch.
    """
    try:
        cfg_ok = client.saved_config_db() == client.config_db()
    except CommandError:
        cfg_ok = False
    try:
        frr_ok = not compute_delta(
            parse_frr_config(client.saved_frr_config()),
            parse_frr_config(client.frr_running_config()),
        )
    except CommandError:
        frr_ok = False
    return cfg_ok, frr_ok


def persist(client: SonicClient) -> StepOutcome:
    """Save CONFIG_DB and FRR config unless already saved; verify saved == running."""
    out = StepOutcome(client.device, "persist", NOOP)
    cfg_ok, frr_ok = saved_matches_running(client)
    rc = 0
    if not cfg_ok:
        rc = max(
            rc, client.transport.run(["config", "save", "-y"], timeout=GCU_TIMEOUT_S).returncode
        )
    if not frr_ok:
        rc = max(rc, client.transport.run(["vtysh", "-c", "write memory"], timeout=60).returncode)
    wrote = not (cfg_ok and frr_ok)
    if wrote:
        cfg_ok, frr_ok = saved_matches_running(client)
    out.detail["saved_digests"] = client.saved_file_digests()
    out.detail["config_db_saved_equals_running"] = cfg_ok
    out.detail["frr_saved_equals_running"] = frr_ok
    if not wrote:
        return out
    return _settled(rc, cfg_ok and frr_ok, "persist", client.device, out)
