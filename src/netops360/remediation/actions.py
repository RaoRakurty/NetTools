"""The remediation allowlist and the refusal policy (spec "Controlled remediation").

Each allowlisted action names: the cause it answers, its preconditions (prechecks
bound into the plan digest and re-run before apply), its blast radius, its single
bounded operation, and its postconditions. Anything else is refused: the incident
is ESCALATED and no plan is created.
"""

from __future__ import annotations

from dataclasses import dataclass

from netops360.incidents.models import Cause
from netops360.planning.models import RiskLevel


@dataclass(frozen=True)
class ActionSpec:
    name: str
    cause: Cause
    operation: str  # the one bounded write (plan operation kind)
    risk: RiskLevel
    preconditions: tuple[str, ...]
    postconditions: tuple[str, ...]
    blast_radius: str


ALLOWLIST: dict[str, ActionSpec] = {
    "restore-port-admin-state": ActionSpec(
        name="restore-port-admin-state",
        cause=Cause.CONFIG_DRIFT,
        operation="gcu-apply",
        risk="low",
        preconditions=(
            "fault still present: the port(s) are admin down in running CONFIG_DB",
            "intent wants the port(s) admin up",
            "the whole managed-scope diff is exactly the planned PORT admin_status patch",
            "no owned-FRR drift on the device",
            "platform prechecks (identity, single BGP owner, GCU, readiness, services)",
            "device not held for recovery; no maintenance window",
        ),
        postconditions=(
            "GCU postcondition: no remaining managed-scope patch",
            "device postcheck: interfaces up, all sessions Established, routes/ECMP, "
            "running == intended, negotiated hold",
            "fabric stage gate and full non-disruptive validation suite",
        ),
        blast_radius="one device, one CONFIG_DB field per drifted port (admin up adds a path "
        "back; it never removes one)",
    ),
    "reapply-owned-frr": ActionSpec(
        name="reapply-owned-frr",
        cause=Cause.CONFIG_DRIFT,
        operation="frr-apply",
        risk="medium",
        preconditions=(
            "fault still present: owned FRR constructs differ from intent",
            "the FRR delta is exactly the planned one and bounded in size",
            "no CONFIG_DB managed-scope drift on the device",
            "platform prechecks; not held for recovery; no maintenance window",
        ),
        postconditions=(
            "FRR postcondition: no remaining owned-construct delta",
            "device postcheck, fabric stage gate and full validation suite",
        ),
        blast_radius="one device's owned FRR constructs (declarative vtysh delta back to "
        "intent; policy changes re-evaluate routes on that device)",
    ),
    "reset-bgp-session": ActionSpec(
        name="reset-bgp-session",
        cause=Cause.PROTOCOL_FAILURE,
        operation="bgp-session-recover",
        risk="low",
        preconditions=(
            "fault still present: the session is not Established",
            "configuration intact on the device (no managed-scope or owned-FRR drift)",
            "link oper up on the issuing end",
            "redundancy: the leaf keeps another Established, prefix-carrying uplink",
            "platform prechecks; not held for recovery; no maintenance window",
        ),
        postconditions=(
            "the session re-establishes and learns prefixes",
            "device postcheck, fabric stage gate and full validation suite",
        ),
        blast_radius="one BGP session that is already down (single 'clear bgp ipv4 unicast "
        "<peer>' from the leaf end); the other uplink carries traffic",
    ),
}

REFUSED: dict[Cause, str] = {
    Cause.LINK_FAILURE: "physical link loss is never auto-fixed",
    Cause.DEVICE_UNREACHABLE: "full device outages are never auto-fixed",
    Cause.UNKNOWN: "unknown causes are never auto-fixed",
    Cause.MAINTENANCE: "maintenance shutdowns are never auto-fixed",
    Cause.TELEMETRY_LOSS: "telemetry loss is not a network fault",
}

# Actions the optional (default-off) auto-remediation profile flag may execute with
# a system approval. Still an immutable plan + approval record, flagged in audit.
LAB_SAFE_AUTO = frozenset({"restore-port-admin-state"})


class RemediationRefusedError(Exception):
    def __init__(self, cause: str, reason: str) -> None:
        super().__init__(f"{cause}: {reason}")
        self.cause, self.reason = cause, reason


def check_allowed(cause: Cause, action: str | None, refusal: str | None) -> ActionSpec:
    """Return the allowlisted action for a diagnosis, or raise RemediationRefusedError."""
    if cause in REFUSED:
        raise RemediationRefusedError(str(cause), refusal or REFUSED[cause])
    if action is None or action not in ALLOWLIST:
        raise RemediationRefusedError(
            str(cause), refusal or f"no allowlisted action for {cause} (got {action!r})"
        )
    spec = ALLOWLIST[action]
    if spec.cause is not cause:
        raise RemediationRefusedError(str(cause), f"action {action} does not answer {cause}")
    return spec
