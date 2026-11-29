"""Incident states, causes and the Alertmanager webhook (v4) payload schema.

Incident state machine (validated; every transition is appended to
``incident_transitions``)::

    OPEN -> DIAGNOSING -> REMEDIATION_PROPOSED -> AWAITING_APPROVAL -> REMEDIATING
         -> VALIDATING -> RESOLVED -> CLOSED
    DIAGNOSING -> ESCALATED   (refused cause / no allowlisted action / no redundancy)
    any active state -> ESCALATED (remediation job FAILED/ROLLED_BACK/STALE/...)
    OPEN/DIAGNOSING/REMEDIATION_PROPOSED/AWAITING_APPROVAL/ESCALATED -> RESOLVED
         (every member alert resolved before/without remediation)
    ESCALATED -> DIAGNOSING   (operator asks for a fresh diagnosis)
    ESCALATED -> CLOSED       (alerts resolved after manual recovery)
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class IncidentState(StrEnum):
    OPEN = "OPEN"
    DIAGNOSING = "DIAGNOSING"
    REMEDIATION_PROPOSED = "REMEDIATION_PROPOSED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    REMEDIATING = "REMEDIATING"
    VALIDATING = "VALIDATING"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


_S = IncidentState

ALLOWED: dict[IncidentState, frozenset[IncidentState]] = {
    _S.OPEN: frozenset({_S.DIAGNOSING, _S.RESOLVED}),
    _S.DIAGNOSING: frozenset({_S.REMEDIATION_PROPOSED, _S.ESCALATED, _S.RESOLVED}),
    _S.REMEDIATION_PROPOSED: frozenset({_S.AWAITING_APPROVAL, _S.ESCALATED, _S.RESOLVED}),
    _S.AWAITING_APPROVAL: frozenset({_S.REMEDIATING, _S.ESCALATED, _S.RESOLVED}),
    _S.REMEDIATING: frozenset({_S.VALIDATING, _S.ESCALATED}),
    _S.VALIDATING: frozenset({_S.RESOLVED, _S.ESCALATED}),
    _S.RESOLVED: frozenset({_S.CLOSED}),
    _S.ESCALATED: frozenset({_S.DIAGNOSING, _S.RESOLVED, _S.CLOSED}),
    _S.CLOSED: frozenset(),
}

# States in which a remediation job may be in flight (alerts resolving must not
# short-circuit them: the job's own validation decides).
REMEDIATION_IN_FLIGHT = frozenset({_S.REMEDIATING, _S.VALIDATING})
ACTIVE = frozenset(set(IncidentState) - {_S.CLOSED})


class IncidentTransitionError(ValueError):
    pass


def check_incident_transition(src: IncidentState, dst: IncidentState) -> None:
    if dst not in ALLOWED[src]:
        raise IncidentTransitionError(f"forbidden incident transition {src} -> {dst}")


class Cause(StrEnum):
    CONFIG_DRIFT = "CONFIG_DRIFT"
    PROTOCOL_FAILURE = "PROTOCOL_FAILURE"
    LINK_FAILURE = "LINK_FAILURE"
    DEVICE_UNREACHABLE = "DEVICE_UNREACHABLE"
    TELEMETRY_LOSS = "TELEMETRY_LOSS"
    MAINTENANCE = "MAINTENANCE"
    UNKNOWN = "UNKNOWN"


# --------------------------------------------------------------------------- webhook


_FP_RE = re.compile(r"^[0-9a-f]{1,32}$")
_LABEL_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
MAX_ALERTS_PER_DELIVERY = 200
MAX_LABELS = 64
MAX_VALUE_LEN = 2048


def parse_am_time(text: str) -> datetime | None:
    """RFC 3339 as Alertmanager sends it (nanosecond fractions, 'Z'); the Go zero time
    (``0001-01-01T00:00:00Z``, endsAt of a firing alert) maps to None."""
    m = _TS_RE.fullmatch(text)
    if m is None:
        raise ValueError(f"invalid RFC 3339 timestamp {text!r}")
    base, frac, tz = m.group(1), (m.group(2) or ".0")[1:], m.group(3)
    if base.startswith("0001-01-01"):
        return None
    micro = (frac + "000000")[:6]
    tz = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{base}.{micro}{tz}").astimezone(UTC)


def canonical_time(text: str) -> str:
    """Canonical UTC form used in dedup keys (microsecond precision)."""
    dt = parse_am_time(text)
    if dt is None:
        return "0001-01-01T00:00:00.000000Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _check_kv(d: dict[str, str], what: str) -> dict[str, str]:
    if len(d) > MAX_LABELS:
        raise ValueError(f"too many {what} ({len(d)} > {MAX_LABELS})")
    for k, v in d.items():
        if _LABEL_KEY_RE.fullmatch(k) is None:
            raise ValueError(f"invalid {what} name {k!r}")
        if len(v) > MAX_VALUE_LEN:
            raise ValueError(f"{what} {k} value too long")
    return d


class AmAlert(BaseModel):
    """One alert of an Alertmanager webhook notification (version 4)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str
    endsAt: str = "0001-01-01T00:00:00Z"
    generatorURL: str = Field(default="", max_length=4096)
    fingerprint: str

    @field_validator("labels")
    @classmethod
    def _labels(cls, v: dict[str, str]) -> dict[str, str]:
        if "alertname" not in v:
            raise ValueError("alert has no alertname label")
        return _check_kv(v, "label")

    @field_validator("annotations")
    @classmethod
    def _annotations(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_kv(v, "annotation")

    @field_validator("startsAt", "endsAt")
    @classmethod
    def _ts(cls, v: str) -> str:
        parse_am_time(v)
        return v

    @field_validator("fingerprint")
    @classmethod
    def _fp(cls, v: str) -> str:
        if _FP_RE.fullmatch(v) is None:
            raise ValueError("fingerprint must be 1-32 lowercase hex characters")
        return v

    @property
    def alertname(self) -> str:
        return self.labels["alertname"]

    @property
    def starts_at(self) -> str:
        return canonical_time(self.startsAt)

    @property
    def ends_at(self) -> str | None:
        return None if parse_am_time(self.endsAt) is None else canonical_time(self.endsAt)

    def dedup_key(self) -> str:
        """T12 dedup key: fingerprint + status + startsAt."""
        return f"{self.fingerprint}|{self.status}|{self.starts_at}"


class AmWebhook(BaseModel):
    """Alertmanager webhook notification payload, version 4 (docs: configuration ->
    webhook_config). Unknown top-level fields are ignored, known ones are typed."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    version: Literal["4"]
    groupKey: str = Field(max_length=4096)
    truncatedAlerts: int = Field(default=0, ge=0)
    status: Literal["firing", "resolved"]
    receiver: str = Field(max_length=256)
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str = Field(default="", max_length=4096)
    alerts: list[AmAlert] = Field(min_length=1, max_length=MAX_ALERTS_PER_DELIVERY)
