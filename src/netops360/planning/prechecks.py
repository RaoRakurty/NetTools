"""Prechecks bound into the plan (precheck_result_digest) and re-run before apply.

Only pass/fail outcomes enter the digest, so it is stable while the fabric is
healthy and changes the moment a precondition flips (fail closed: STALE).
"""

from __future__ import annotations

from typing import Any

from netops360.errors import NetOps360Error
from netops360.lab.generated import GeneratedEnv
from netops360.planning.models import PrecheckResult
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import used_ports
from netops360.sonic.frr_config import parse_frr_config
from netops360.validation.live import (
    bgp_established,
    check_identity,
    check_interfaces,
    check_services,
)

PRECHECK_NAMES = (
    "sonic-identity",
    "single-bgp-owner",
    "gcu-available",
    "ready-for-writes",
    "services-running",
    "bgp-established",
    "interfaces-and-ips",
    "frr-owned-constructs-parseable",
    "not-held-for-recovery",
)


def device_prechecks(
    gen: GeneratedEnv,
    client: SonicClient,
    *,
    frr_text: str,
    recovery_holds: dict[str, str],
) -> tuple[list[PrecheckResult], dict[str, Any]]:
    """Run every precheck on one device. Returns (results, details for evidence)."""
    name = client.device
    details: dict[str, Any] = {}
    out: list[PrecheckResult] = []

    def add(check: str, passed: bool, detail: Any) -> None:
        out.append(PrecheckResult(device=name, check=check, passed=passed))
        details[check] = detail

    def guarded(check: str, fn: Any) -> None:
        try:
            passed, detail = fn()
        except NetOps360Error as exc:
            passed, detail = False, {"error": f"{type(exc).__name__}: {exc}"}
        add(check, passed, detail)

    def ident() -> tuple[bool, Any]:
        r = check_identity(client)
        return r.passed, r.detail

    def owner() -> tuple[bool, Any]:
        daemons = client.bgp_config_daemons()
        return not daemons, {"bgp_config_daemons": list(daemons)}

    def gcu() -> tuple[bool, Any]:
        ok = client.gcu_available()
        return ok, {"gcu_available": ok}

    def ready() -> tuple[bool, Any]:
        r = client.readiness(used_ports(gen.candidate_config_db(name)))
        return bool(r["ready"]), r

    def services() -> tuple[bool, Any]:
        r = check_services(client)
        return r.passed, r.detail

    def bgp() -> tuple[bool, Any]:
        r = bgp_established(client, gen.expectations["bgp"]["devices"][name])
        return r.passed, r.detail

    def interfaces() -> tuple[bool, Any]:
        r = check_interfaces(client, gen.devices[name])
        return r.passed, r.detail

    def parseable() -> tuple[bool, Any]:
        cfg = parse_frr_config(frr_text)
        return not cfg.unsupported, {"unsupported": list(cfg.unsupported)}

    guarded("sonic-identity", ident)
    guarded("single-bgp-owner", owner)
    guarded("gcu-available", gcu)
    guarded("ready-for-writes", ready)
    guarded("services-running", services)
    guarded("bgp-established", bgp)
    guarded("interfaces-and-ips", interfaces)
    guarded("frr-owned-constructs-parseable", parseable)
    holder = recovery_holds.get(name)
    add("not-held-for-recovery", holder is None, {"recovery_job": holder})
    return out, details
