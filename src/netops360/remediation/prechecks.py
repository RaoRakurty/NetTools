"""Remediation prechecks: bound into the plan's precheck digest and re-run by the
executor right before the write (ADR-0012 revalidation). A remediation starts from
a degraded fabric, so the change-plan checks that *expect health* (all sessions
Established, all interfaces up) are replaced by action-specific checks that expect
the diagnosed fault to be still present and nothing else to differ.

Only (device, check, passed) enters the digest, so a self-healed fault, extra drift
or lost redundancy between plan and execute makes the job STALE (nothing written).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from netops360.errors import NetOps360Error
from netops360.lab.generated import GeneratedEnv
from netops360.planning.models import PrecheckResult
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch, used_ports
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.validation.live import check_identity, check_services

Check = tuple[bool, Any]


def _diff(gen: GeneratedEnv, client: SonicClient, frr_text: str) -> tuple[list[Any], list[str]]:
    name = client.device
    patch = compute_patch(client.config_db(), gen.candidate_config_db(name))
    delta = compute_delta(parse_frr_config(frr_text), parse_frr_config(gen.candidate_frr(name)))
    return patch, delta


def action_checks(
    gen: GeneratedEnv, client: SonicClient, *, frr_text: str, remediation: dict[str, Any]
) -> list[tuple[str, Callable[[], Check]]]:
    """Action-specific (fault-present / scope / redundancy) checks, as lazy callables."""
    action = str(remediation.get("action"))
    params: dict[str, Any] = dict(remediation.get("params", {}))
    name = client.device

    if action == "restore-port-admin-state":
        ports = [str(p) for p in params.get("ports", [])]

        def port_down() -> Check:
            cfg = client.config_db().get("PORT", {})
            admin = {p: cfg.get(p, {}).get("admin_status", "") for p in ports}
            return bool(ports) and all(v != "up" for v in admin.values()), admin

        def intent_up() -> Check:
            cand = gen.candidate_config_db(name).get("PORT", {})
            want = {p: cand.get(p, {}).get("admin_status", "") for p in ports}
            return all(v == "up" for v in want.values()), want

        def scope() -> Check:
            patch, delta = _diff(gen, client, frr_text)
            ok = patch == params.get("patch") and not delta
            return ok, {"patch": patch, "planned": params.get("patch"), "frr_delta": delta}

        return [
            ("fault-present:port-admin-down", port_down),
            ("intent-wants-port-up", intent_up),
            ("diff-within-action-scope", scope),
        ]

    if action == "reapply-owned-frr":

        def drift_present() -> Check:
            _patch, delta = _diff(gen, client, frr_text)
            return bool(delta), {"frr_delta": delta}

        def scope() -> Check:
            patch, delta = _diff(gen, client, frr_text)
            ok = delta == params.get("frr_delta") and not patch
            return ok, {"frr_delta": delta, "planned": params.get("frr_delta"), "patch": patch}

        return [("fault-present:frr-drift", drift_present), ("diff-within-action-scope", scope)]

    if action == "reset-bgp-session":
        peer_ip = str(params.get("peer_ip"))
        peer_device = str(params.get("peer_device"))

        def session_down() -> Check:
            p = client.bgp_summary().get(peer_ip)
            state = p.state if p is not None else "ABSENT"
            return state != "Established", {"peer_ip": peer_ip, "state": state}

        def config_intact() -> Check:
            patch, delta = _diff(gen, client, frr_text)
            return not patch and not delta, {"patch": patch, "frr_delta": delta}

        def link_up() -> Check:
            port = next(
                (i.port for i in gen.devices[name].interfaces if i.peer_device == peer_device), ""
            )
            st = client.port_oper_status(port) if port else {}
            return st.get("oper_status") == "up", {"port": port, **st}

        def redundancy() -> Check:
            summary = client.bgp_summary()
            others = {
                p["peer_device"]: (
                    summary[p["peer_ip"]].state if p["peer_ip"] in summary else "ABSENT",
                    summary[p["peer_ip"]].pfx_rcd if p["peer_ip"] in summary else 0,
                )
                for p in gen.expectations["bgp"]["devices"][name]["peers"]
                if p["peer_device"] != peer_device
            }
            ok = any(s == "Established" and n > 0 for s, n in others.values())
            return ok, {"other_uplinks": others}

        return [
            ("fault-present:session-down", session_down),
            ("config-intact", config_intact),
            ("link-oper-up", link_up),
            ("redundancy:other-uplink-established", redundancy),
        ]

    return [("action-allowlisted", lambda: (False, {"action": action}))]


def remediation_prechecks(
    gen: GeneratedEnv,
    client: SonicClient,
    *,
    frr_text: str,
    recovery_holds: dict[str, str],
    remediation: dict[str, Any],
) -> tuple[list[PrecheckResult], dict[str, Any]]:
    """Platform prechecks (without the health checks the fault breaks) + action checks."""
    name = client.device
    details: dict[str, Any] = {}
    out: list[PrecheckResult] = []

    def guarded(check: str, fn: Callable[[], Check]) -> None:
        try:
            passed, detail = fn()
        except (NetOps360Error, ValueError) as exc:
            passed, detail = False, {"error": f"{type(exc).__name__}: {exc}"}
        out.append(PrecheckResult(device=name, check=check, passed=passed))
        details[check] = detail

    def ident() -> Check:
        r = check_identity(client)
        return r.passed, r.detail

    def owner() -> Check:
        daemons = client.bgp_config_daemons()
        return not daemons, {"bgp_config_daemons": list(daemons)}

    def gcu() -> Check:
        ok = client.gcu_available()
        return ok, {"gcu_available": ok}

    def ready() -> Check:
        r = client.readiness(used_ports(gen.candidate_config_db(name)))
        return bool(r["ready"]), r

    def services() -> Check:
        r = check_services(client)
        return r.passed, r.detail

    def parseable() -> Check:
        cfg = parse_frr_config(frr_text)
        return not cfg.unsupported, {"unsupported": list(cfg.unsupported)}

    guarded("sonic-identity", ident)
    guarded("single-bgp-owner", owner)
    if remediation.get("action") == "restore-port-admin-state":
        guarded("gcu-available", gcu)
    guarded("ready-for-writes", ready)
    guarded("services-running", services)
    guarded("frr-owned-constructs-parseable", parseable)
    holder = recovery_holds.get(name)
    out.append(PrecheckResult(device=name, check="not-held-for-recovery", passed=holder is None))
    details["not-held-for-recovery"] = {"recovery_job": holder}
    for check, fn in action_checks(gen, client, frr_text=frr_text, remediation=remediation):
        guarded(check, fn)
    return out, details
