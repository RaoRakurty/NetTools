"""Runtime settings (``config/profiles/<profile>.yml``), selected by --profile / env.

Environment overrides: ``NETOPS360_PROFILE`` (profile name) and ``NETOPS360_DB``
(SQLite path). Relative paths resolve against the repository root.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from netops360.errors import NetOps360Error

PROFILE_ENV = "NETOPS360_PROFILE"
DB_ENV = "NETOPS360_DB"
_PROFILE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = "default"
    repo: Path = Field(default_factory=Path.cwd)
    db_path: Path = Path("tmp/state/netops360.db")
    backups_dir: Path = Path("backups")
    evidence_dir: Path = Path("artifacts/evidence")
    plan_expiry_s: int = Field(1800, ge=30, le=86400)
    approval_ttl_s: int = Field(1800, ge=1, le=86400)
    allow_self_approval: bool = False
    worker_lease_s: int = Field(30, ge=5)
    worker_heartbeat_s: int = Field(5, ge=1)
    lock_ttl_s: int = Field(120, ge=10)
    job_stuck_after_s: int = Field(900, ge=60)
    leaf_batch_size: int = Field(2, ge=1, le=16)
    backup_retention: int = Field(20, ge=1)
    api_body_limit_bytes: int = Field(65536, ge=1024)
    # F5: authentication failures per client IP (token bucket: refill/s, capacity);
    # beyond it requests get 429 before any token check or DB write. At most one
    # api.authn audit row per client per window (the rest are counted in it).
    api_auth_fail_rate_per_s: float = Field(0.5, gt=0)
    api_auth_fail_burst: int = Field(20, ge=1)
    api_auth_audit_window_s: int = Field(60, ge=1)
    api_token_file: Path = Path("secrets/api_tokens.json")
    telemetry_exporter_url: str | None = None
    # Slice G: alert ingestion, incidents, remediation
    webhook_body_limit_bytes: int = Field(262144, ge=1024, le=4194304)
    webhook_rate_per_s: float = Field(2.0, gt=0)  # token bucket refill per source
    webhook_burst: int = Field(30, ge=1)  # token bucket capacity per source
    # F10: bytes of each delivery's raw body kept in the append-only table (the
    # parsed alerts and the full body's SHA-256 are always kept)
    webhook_raw_body_store_bytes: int = Field(16384, ge=0, le=262144)
    incident_auto_diagnose: bool = True  # worker diagnoses OPEN incidents (read-only)
    incident_auto_plan: bool = True  # ...and proposes a plan; execution needs approval
    incident_settle_s: int = Field(20, ge=0)  # let correlated alerts arrive first
    diagnosis_lease_s: int = Field(180, ge=10)
    # Default OFF. When on, allowlisted lab-safe actions get a SYSTEM approval
    # (immutable plan + approval record, audit-flagged AUTO_REMEDIATION) and are queued.
    remediation_auto_execute: bool = False

    def path(self, p: Path) -> Path:
        return p if p.is_absolute() else self.repo / p

    @property
    def db(self) -> Path:
        return self.path(self.db_path)

    @property
    def backups(self) -> Path:
        return self.path(self.backups_dir)

    @property
    def evidence(self) -> Path:
        return self.path(self.evidence_dir)

    @property
    def token_file(self) -> Path:
        return self.path(self.api_token_file)


def load_settings(repo: Path | None = None, profile: str | None = None) -> Settings:
    root = (repo or Path.cwd()).resolve()
    name = profile or os.environ.get(PROFILE_ENV) or "default"
    if _PROFILE_RE.fullmatch(name) is None:
        raise NetOps360Error(f"invalid profile name {name!r}")
    path = root / "config" / "profiles" / f"{name}.yml"
    data: dict[str, object] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text())
        if not isinstance(loaded, dict):
            raise NetOps360Error(f"{path} is not a mapping")
        data = loaded
    elif name != "default":
        raise NetOps360Error(f"unknown profile {name!r} ({path} missing)")
    data["repo"] = root
    data.setdefault("profile", name)
    if os.environ.get(DB_ENV):
        data["db_path"] = Path(os.environ[DB_ENV])
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        raise NetOps360Error(f"invalid profile {name}: {exc}") from None
