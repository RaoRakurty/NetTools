"""ChangePlan / Approval models and the canonical-JSON digest (ADR-0012).

The plan digest is SHA-256 over canonical JSON (sorted keys, no whitespace,
UTF-8) of every plan field except ``digest`` itself. That is a superset of the
ADR-0012 field list (it also binds plan id, creator, creation time,
environment, stages and approval requirement), so any edit is detected.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RiskLevel = Literal["none", "low", "medium", "high"]
ApprovalRequirement = Literal["none", "single-approver"]
OperationKind = Literal[
    "backup",
    "checkpoint",
    "gcu-apply",
    "frr-apply",
    "bgp-session-reset",
    "bgp-session-recover",
    "postcheck",
    "persist",
    "stage-gate",
]


def canonical_json(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256_of(data: Any) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Operation(_Frozen):
    seq: int
    stage: str
    device: str
    kind: OperationKind
    disruptive: bool = False
    detail: dict[str, Any] = Field(default_factory=dict)


class Stage(_Frozen):
    name: str  # "canary" | "batch-N"
    devices: list[str]


class DeviceDiff(_Frozen):
    config_db_patch: list[dict[str, Any]]
    frr_delta: list[str]
    # running state not yet persisted ("config_db" / "frr"): a persist-only change
    unsaved: list[str] = Field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.config_db_patch and not self.frr_delta and not self.unsaved

    @property
    def writes_config(self) -> bool:
        return bool(self.config_db_patch or self.frr_delta)


class PrecheckResult(_Frozen):
    device: str
    check: str
    passed: bool


class ChangePlan(_Frozen):
    plan_id: str
    created_at: str
    creator: str
    environment: str
    git_sha: str
    git_dirty: bool | None
    intent_sha256: str
    generated_manifest_sha256: str
    targets: list[str]
    current_state_snapshot_digest: str
    device_snapshot_digests: dict[str, str]
    diff: dict[str, DeviceDiff]
    diff_digest: str
    prechecks: list[PrecheckResult]
    precheck_result_digest: str
    risk: RiskLevel
    blast_radius: dict[str, Any]
    approval_requirement: ApprovalRequirement
    expires_at: str
    recovery_strategy: dict[str, Any]
    stages: list[Stage]
    operations: list[Operation]
    # Slice G: set only on remediation plans (incident id, allowlisted action, cause,
    # bounded parameters). Bound into the digest; omitted from it when absent so
    # change-plan digests keep their pre-Slice-G form.
    remediation: dict[str, Any] | None = None
    digest: str = ""

    def body(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        data.pop("digest")
        if data.get("remediation") is None:
            data.pop("remediation", None)
        return data

    @property
    def is_remediation(self) -> bool:
        return self.remediation is not None

    def compute_digest(self) -> str:
        return sha256_of(self.body())

    def sealed(self) -> ChangePlan:
        return self.model_copy(update={"digest": self.compute_digest()})

    def verify(self) -> bool:
        return bool(self.digest) and self.digest == self.compute_digest()

    @property
    def write_operations(self) -> list[Operation]:
        return [o for o in self.operations if o.kind not in ("backup", "postcheck", "stage-gate")]

    @property
    def changed_devices(self) -> list[str]:
        return sorted(d for d, diff in self.diff.items() if not diff.empty)

    @property
    def prechecks_passed(self) -> bool:
        return all(p.passed for p in self.prechecks)


class Approval(_Frozen):
    approval_id: str
    plan_id: str
    plan_digest: str
    approver: str
    approved_at: str
    expires_at: str
    reason: str = ""
    self_approved: bool = False
    consumed_at: str | None = None
    consumed_by_job: str | None = None


def diff_digest(diff: dict[str, DeviceDiff]) -> str:
    return sha256_of({d: v.model_dump(mode="json") for d, v in sorted(diff.items())})


def precheck_digest(results: list[PrecheckResult]) -> str:
    rows = sorted((r.device, r.check, r.passed) for r in results)
    return sha256_of([list(r) for r in rows])
