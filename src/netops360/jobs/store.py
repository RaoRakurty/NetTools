"""SQLite (WAL) store for plans, approvals, jobs, locks and audit (ADR-0011/0012).

* ``plans`` rows are immutable (trigger) and re-verified on every read.
* ``approvals`` may only have ``consumed_at``/``consumed_by_job`` set once (trigger).
* ``job_transitions``, ``job_steps`` and ``audit_events`` are append-only (triggers).
* Device locks are acquired in sorted order inside one ``BEGIN IMMEDIATE``
  transaction; every acquisition takes a new value from the monotonic
  ``fencing_counter``. Writers call :meth:`JobStore.check_fence` before every write.
* All persisted times are UTC strings from the injected clock.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from netops360.clock import Clock, SystemClock, iso, parse_iso
from netops360.errors import NetOps360Error
from netops360.evidence.redact import redact_obj
from netops360.jobs.states import EXECUTING, TERMINAL, JobState, check_transition
from netops360.planning.models import Approval, ChangePlan, sha256_of

SCHEMA_VERSION = 1
JOB_KINDS = ("change", "remediation")


class StoreError(NetOps360Error):
    """Base class for job-store refusals."""


class NotFoundError(StoreError):
    pass


class TamperError(StoreError):
    """A persisted plan no longer matches its digest."""


class ApprovalError(StoreError):
    """Approval refused (wrong state, digest mismatch, self-approval, expired plan...)."""


class ReplayError(StoreError):
    """An approval was already consumed (replay) or the plan was already executed."""


class ApprovalExpiredError(StoreError):
    pass


class LockUnavailableError(StoreError):
    pass


class LockLostError(StoreError):
    """The fencing token no longer matches: another holder took the device."""


class LeaseLostError(StoreError):
    """The worker no longer holds the job lease."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    environment TEXT NOT NULL,
    creator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    request_key TEXT UNIQUE,
    body_json TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS plans_immutable BEFORE UPDATE ON plans
BEGIN SELECT RAISE(ABORT, 'plans are immutable'); END;
CREATE TRIGGER IF NOT EXISTS plans_no_delete BEFORE DELETE ON plans
BEGIN SELECT RAISE(ABORT, 'plans are immutable'); END;

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id),
    plan_digest TEXT NOT NULL,
    approver TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    self_approved INTEGER NOT NULL DEFAULT 0,
    consumed_at TEXT,
    consumed_by_job TEXT
);
CREATE TRIGGER IF NOT EXISTS approvals_single_use BEFORE UPDATE ON approvals
WHEN OLD.consumed_at IS NOT NULL
  OR NEW.approval_id IS NOT OLD.approval_id OR NEW.plan_id IS NOT OLD.plan_id
  OR NEW.plan_digest IS NOT OLD.plan_digest OR NEW.approver IS NOT OLD.approver
  OR NEW.approved_at IS NOT OLD.approved_at OR NEW.expires_at IS NOT OLD.expires_at
  OR NEW.reason IS NOT OLD.reason OR NEW.self_approved IS NOT OLD.self_approved
BEGIN SELECT RAISE(ABORT, 'approvals are single-use and otherwise immutable'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    plan_id TEXT REFERENCES plans(plan_id),
    environment TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    execute_requested_at TEXT,
    executed_by TEXT,
    approval_id TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    heartbeat_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    write_phase TEXT NOT NULL DEFAULT 'none',
    last_safe_step TEXT,
    options_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    evidence_path TEXT,
    recovery_resolved_at TEXT,
    recovery_resolved_by TEXT,
    recovery_resolution_json TEXT,
    evidence_manifest_sha256 TEXT
);
CREATE TABLE IF NOT EXISTS job_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER IF NOT EXISTS transitions_no_update BEFORE UPDATE ON job_transitions
BEGIN SELECT RAISE(ABORT, 'job_transitions is append-only'); END;
CREATE TRIGGER IF NOT EXISTS transitions_no_delete BEFORE DELETE ON job_transitions
BEGIN SELECT RAISE(ABORT, 'job_transitions is append-only'); END;

CREATE TABLE IF NOT EXISTS job_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    at TEXT NOT NULL,
    device TEXT NOT NULL DEFAULT '',
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TRIGGER IF NOT EXISTS steps_no_update BEFORE UPDATE ON job_steps
BEGIN SELECT RAISE(ABORT, 'job_steps is append-only'); END;
CREATE TRIGGER IF NOT EXISTS steps_no_delete BEFORE DELETE ON job_steps
BEGIN SELECT RAISE(ABORT, 'job_steps is append-only'); END;

CREATE TABLE IF NOT EXISTS device_locks (
    device TEXT PRIMARY KEY,
    holder_job_id TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    recovery_hold INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fencing_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO fencing_counter (id, value) VALUES (1, 0);
CREATE TRIGGER IF NOT EXISTS fencing_monotonic BEFORE UPDATE ON fencing_counter
WHEN NEW.value <= OLD.value
BEGIN SELECT RAISE(ABORT, 'fencing counter must increase'); END;

CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    correlation_id TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    host TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    stopped_at TEXT
);

CREATE TABLE IF NOT EXISTS validation_runs (
    run_id TEXT PRIMARY KEY,
    suite TEXT NOT NULL,
    environment TEXT NOT NULL,
    state TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    result_json TEXT,
    evidence_path TEXT
);
"""


@dataclass(frozen=True)
class Job:
    job_id: str
    kind: str
    state: JobState
    plan_id: str | None
    environment: str
    idempotency_key: str | None
    created_by: str
    created_at: str
    updated_at: str
    execute_requested_at: str | None
    executed_by: str | None
    approval_id: str | None
    lease_owner: str | None
    lease_expires_at: str | None
    heartbeat_at: str | None
    cancel_requested: bool
    write_phase: str
    last_safe_step: str | None
    options: dict[str, Any]
    result: dict[str, Any] | None
    evidence_path: str | None
    recovery_resolved_at: str | None = None
    recovery_resolved_by: str | None = None
    recovery_resolution: dict[str, Any] | None = None
    evidence_manifest_sha256: str | None = None

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["state"] = str(self.state)
        return d


def _job(row: sqlite3.Row) -> Job:
    return Job(
        job_id=row["job_id"],
        kind=row["kind"],
        state=JobState(row["state"]),
        plan_id=row["plan_id"],
        environment=row["environment"],
        idempotency_key=row["idempotency_key"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        execute_requested_at=row["execute_requested_at"],
        executed_by=row["executed_by"],
        approval_id=row["approval_id"],
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        heartbeat_at=row["heartbeat_at"],
        cancel_requested=bool(row["cancel_requested"]),
        write_phase=row["write_phase"],
        last_safe_step=row["last_safe_step"],
        options=json.loads(row["options_json"] or "{}"),
        result=json.loads(row["result_json"]) if row["result_json"] else None,
        evidence_path=row["evidence_path"],
        recovery_resolved_at=row["recovery_resolved_at"],
        recovery_resolved_by=row["recovery_resolved_by"],
        recovery_resolution=(
            json.loads(row["recovery_resolution_json"]) if row["recovery_resolution_json"] else None
        ),
        evidence_manifest_sha256=row["evidence_manifest_sha256"],
    )


def _approval(row: sqlite3.Row) -> Approval:
    return Approval(
        approval_id=row["approval_id"],
        plan_id=row["plan_id"],
        plan_digest=row["plan_digest"],
        approver=row["approver"],
        approved_at=row["approved_at"],
        expires_at=row["expires_at"],
        reason=row["reason"],
        self_approved=bool(row["self_approved"]),
        consumed_at=row["consumed_at"],
        consumed_by_job=row["consumed_by_job"],
    )


# Additive, idempotent column migrations for DBs created by an older schema
# (CREATE TABLE IF NOT EXISTS never alters an existing table).
_ADDED_COLUMNS = (
    ("jobs", "recovery_resolved_by", "TEXT"),
    ("jobs", "recovery_resolution_json", "TEXT"),
    ("jobs", "evidence_manifest_sha256", "TEXT"),
)

# DB-pinned approval policy (ADR-0012 addendum, F3). Written only by the server
# processes from their profile (``netops api serve`` / ``netops worker run``); read by
# every approval path. Absent = self-approval refused (fail closed).
POLICY_SELF_APPROVAL = "policy.allow_self_approval"


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def new_id() -> str:
    return uuid.uuid4().hex


class JobStore:
    def __init__(self, path: Path, *, clock: Clock | None = None) -> None:
        self.path = path
        self.clock: Clock = clock or SystemClock()

    # ------------------------------------------------------------------ plumbing

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def init(self) -> JobStore:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            _migrate(conn)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
        finally:
            conn.close()
        self.path.chmod(0o600)
        return self

    def now(self) -> str:
        return iso(self.clock.now())

    def _later(self, seconds: float) -> str:
        return iso(self.clock.now() + timedelta(seconds=seconds))

    # ------------------------------------------------------------------ audit

    def audit(  # noqa: PLR0917
        self,
        actor: str,
        action: str,
        target: str = "",
        outcome: str = "ok",
        detail: dict[str, Any] | None = None,
        correlation_id: str = "",
        conn: sqlite3.Connection | None = None,
    ) -> None:
        row = (
            self.now(),
            actor,
            action,
            target,
            outcome,
            correlation_id,
            json.dumps(redact_obj(detail or {}), sort_keys=True, default=str),
        )
        sql = (
            "INSERT INTO audit_events (at, actor, action, target, outcome, correlation_id, "
            "detail_json) VALUES (?,?,?,?,?,?,?)"
        )
        if conn is not None:
            conn.execute(sql, row)
            return
        with self.tx() as c:
            c.execute(sql, row)

    def audit_events(self, target: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.read() as c:
            if target is None:
                rows = c.execute(
                    "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM audit_events WHERE target = ? ORDER BY id DESC LIMIT ?",
                    (target, limit),
                ).fetchall()
        return [dict(r) | {"detail": json.loads(r["detail_json"])} for r in reversed(rows)]

    def bump_counter(
        self, name: str, conn: sqlite3.Connection | None = None, amount: int = 1
    ) -> None:
        sql = (
            "INSERT INTO counters (name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value"
        )
        if conn is not None:
            conn.execute(sql, (name, amount))
            return
        with self.tx() as c:
            c.execute(sql, (name, amount))

    # ------------------------------------------------------------------ policy

    def pin_self_approval_policy(self, allowed: bool, actor: str, source: str) -> bool:
        """Pin the self-approval policy (server side, F3). Audited when it changes.
        Returns True if the pinned value changed."""
        value = json.dumps({"allowed": bool(allowed), "source": source, "set_by": actor})
        with self.tx() as c:
            row = c.execute(
                "SELECT value FROM meta WHERE key = ?", (POLICY_SELF_APPROVAL,)
            ).fetchone()
            before = json.loads(row["value"]) if row is not None else None
            if before is not None and before.get("allowed") == bool(allowed):
                return False
            c.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (POLICY_SELF_APPROVAL, value),
            )
            self.audit(
                actor,
                "policy.self-approval",
                POLICY_SELF_APPROVAL,
                "changed",
                {
                    "before": None if before is None else before.get("allowed"),
                    "after": bool(allowed),
                    "source": source,
                    "audit_flag": "SELF_APPROVAL_ENABLED" if allowed else "",
                },
                conn=c,
            )
            return True

    def self_approval_policy(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        """The pinned policy; unpinned = refused (fail closed)."""

        def read(c: sqlite3.Connection) -> dict[str, Any]:
            row = c.execute(
                "SELECT value FROM meta WHERE key = ?", (POLICY_SELF_APPROVAL,)
            ).fetchone()
            if row is None:
                return {"allowed": False, "source": "unpinned (default: refused)"}
            data = json.loads(row["value"])
            return {"allowed": bool(data.get("allowed")), "source": str(data.get("source"))}

        if conn is not None:
            return read(conn)
        with self.read() as c:
            return read(c)

    # ------------------------------------------------------------------ plans

    def save_plan(
        self,
        plan: ChangePlan,
        *,
        request_key: str | None = None,
        correlation_id: str = "",
        kind: str = "change",
    ) -> Job:
        """Persist an immutable plan plus its job (CREATED -> PLANNED -> ...).

        ``kind`` is "change" (intent rollout) or "remediation" (Slice G: one bounded,
        allowlisted action for an incident). Both run through the same worker/executor.
        """
        if kind not in JOB_KINDS:
            raise StoreError(f"unknown job kind {kind!r}")
        if (kind == "remediation") != plan.is_remediation:
            raise StoreError("job kind 'remediation' requires a remediation plan (and only it)")
        if not plan.verify():
            raise TamperError(f"plan {plan.plan_id} is not sealed with a valid digest")
        with self.tx() as c:
            if request_key is not None:
                hit = c.execute(
                    "SELECT * FROM plans WHERE request_key = ?", (request_key,)
                ).fetchone()
                if hit is not None:
                    prior = self._verified_plan(hit)
                    same = (
                        prior.creator == plan.creator
                        and prior.environment == plan.environment
                        and prior.targets == plan.targets
                        and prior.is_remediation == plan.is_remediation
                    )
                    if not same:  # F11: a key never returns someone else's / another plan
                        raise ReplayError(
                            "idempotency key already used for a different request "
                            "(creator, environment, targets or kind differ)"
                        )
                    row = c.execute(
                        "SELECT * FROM jobs WHERE plan_id = ?", (hit["plan_id"],)
                    ).fetchone()
                    return _job(row)
            c.execute(
                "INSERT INTO plans (plan_id, digest, environment, creator, created_at, "
                "expires_at, request_key, body_json) VALUES (?,?,?,?,?,?,?,?)",
                (
                    plan.plan_id,
                    plan.digest,
                    plan.environment,
                    plan.creator,
                    plan.created_at,
                    plan.expires_at,
                    request_key,
                    json.dumps({**plan.body(), "digest": plan.digest}, sort_keys=True),
                ),
            )
            job_id = new_id()
            now = self.now()
            c.execute(
                "INSERT INTO jobs (job_id, kind, state, plan_id, environment, created_by, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    kind,
                    JobState.CREATED,
                    plan.plan_id,
                    plan.environment,
                    plan.creator,
                    now,
                    now,
                ),
            )
            self._insert_transition(c, job_id, None, JobState.CREATED, plan.creator, "plan saved")
            self._move(c, job_id, JobState.PLANNED, plan.creator, f"plan digest {plan.digest}")
            if plan.approval_requirement == "none":
                self._move(c, job_id, JobState.APPROVED, "system", "empty change: no approval")
            else:
                self._move(c, job_id, JobState.WAITING_APPROVAL, plan.creator, "awaiting approval")
            self.audit(
                plan.creator,
                "plan.create",
                plan.plan_id,
                detail={
                    "digest": plan.digest,
                    "job_id": job_id,
                    "targets": plan.targets,
                    "kind": kind,
                },
                correlation_id=correlation_id,
                conn=c,
            )
            return _job(c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())

    def get_plan(self, plan_id: str) -> ChangePlan:
        with self.read() as c:
            row = c.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"plan {plan_id} not found")
        return self._verified_plan(row)

    @staticmethod
    def _verified_plan(row: sqlite3.Row) -> ChangePlan:
        """Recompute the digest over the body exactly as persisted (not a re-serialisation,
        so later optional schema fields cannot invalidate older plans), compare it with
        the row digest and the body's own digest, then parse."""
        try:
            body = json.loads(row["body_json"])
            if not isinstance(body, dict):
                raise ValueError("plan body is not an object")
            stored = body.pop("digest", None)
            recomputed = sha256_of(body)
            body["digest"] = stored
            plan = ChangePlan.model_validate(body)
        except ValueError as exc:
            raise TamperError(f"plan {row['plan_id']} body unreadable: {exc}") from None
        if plan.plan_id != row["plan_id"] or not (stored == row["digest"] == recomputed):
            raise TamperError(
                f"plan {row['plan_id']} FAILED digest verification (stored {row['digest']}, "
                f"recomputed {recomputed}): refusing to use it"
            )
        return plan

    def list_plans(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.read() as c:
            rows = c.execute(
                "SELECT p.plan_id, p.digest, p.environment, p.creator, p.created_at, "
                "p.expires_at, j.job_id, j.state FROM plans p JOIN jobs j ON j.plan_id = p.plan_id "
                "ORDER BY p.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ approvals

    def approve(
        self,
        plan_id: str,
        plan_digest: str,
        approver: str,
        *,
        reason: str = "",
        ttl_s: float,
        correlation_id: str = "",
    ) -> Approval:
        """Bind an approval to one plan digest. Refusals are audited (outside the rolled-back
        transaction); approving an expired plan also marks its job STALE.

        Self-approval is decided by the DB-pinned policy (:meth:`self_approval_policy`),
        never by the caller (F3)."""
        try:
            return self._approve(
                plan_id,
                plan_digest,
                approver,
                reason=reason,
                ttl_s=ttl_s,
                correlation_id=correlation_id,
            )
        except StoreError as exc:
            self.audit(
                approver,
                "plan.approve",
                plan_id,
                "refused",
                {"reason": str(exc), "kind": type(exc).__name__},
                correlation_id,
            )
            if "expired" in str(exc):
                self._stale_if_waiting(plan_id, "plan expired")
            raise

    def _stale_if_waiting(self, plan_id: str, reason: str) -> None:
        with self.tx() as c:
            row = c.execute(
                "SELECT job_id, state FROM jobs WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if row is not None and row["state"] in (JobState.PLANNED, JobState.WAITING_APPROVAL):
                self._move(c, row["job_id"], JobState.STALE, "system", reason)

    def request_execute(
        self,
        plan_id: str,
        actor: str,
        *,
        idempotency_key: str | None = None,
        approval_id: str | None = None,
        options: dict[str, Any] | None = None,
        correlation_id: str = "",
    ) -> Job:
        """Queue the plan's job for the worker, consuming its approval exactly once."""
        try:
            return self._request_execute(
                plan_id,
                actor,
                idempotency_key=idempotency_key,
                approval_id=approval_id,
                options=options,
                correlation_id=correlation_id,
            )
        except StoreError as exc:
            self.audit(
                actor,
                "plan.execute",
                plan_id,
                "refused",
                {"reason": str(exc), "kind": type(exc).__name__},
                correlation_id,
            )
            raise

    def _approve(
        self,
        plan_id: str,
        plan_digest: str,
        approver: str,
        *,
        reason: str = "",
        ttl_s: float,
        correlation_id: str = "",
    ) -> Approval:
        now_dt = self.clock.now()
        with self.tx() as c:
            row = c.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"plan {plan_id} not found")
            plan = self._verified_plan(row)
            job = _job(c.execute("SELECT * FROM jobs WHERE plan_id = ?", (plan_id,)).fetchone())

            def refuse(msg: str) -> ApprovalError:
                return ApprovalError(msg)  # audited by approve() after the rollback

            if plan_digest != plan.digest:
                raise refuse(f"approval digest {plan_digest} does not match plan {plan.digest}")
            if parse_iso(plan.expires_at) <= now_dt:
                raise refuse(f"plan {plan_id} expired at {plan.expires_at}")
            if job.state is not JobState.WAITING_APPROVAL:
                raise refuse(f"plan job is {job.state}, not WAITING_APPROVAL")
            if not plan.prechecks_passed:
                failed = [f"{p.device}:{p.check}" for p in plan.prechecks if not p.passed]
                raise refuse(f"plan prechecks failed {failed}; fix and re-plan")
            self_approved = approver == plan.creator
            policy = self.self_approval_policy(c)
            if self_approved and not policy["allowed"]:
                raise refuse(
                    f"self-approval refused: {approver} created plan {plan_id} "
                    f"(server-pinned policy: {policy['source']})"
                )
            expires = min(now_dt + timedelta(seconds=ttl_s), parse_iso(plan.expires_at))
            appr = Approval(
                approval_id=new_id(),
                plan_id=plan_id,
                plan_digest=plan.digest,
                approver=approver,
                approved_at=iso(now_dt),
                expires_at=iso(expires),
                reason=reason,
                self_approved=self_approved,
            )
            c.execute(
                "INSERT INTO approvals (approval_id, plan_id, plan_digest, approver, approved_at, "
                "expires_at, reason, self_approved) VALUES (?,?,?,?,?,?,?,?)",
                (
                    appr.approval_id,
                    plan_id,
                    appr.plan_digest,
                    approver,
                    appr.approved_at,
                    appr.expires_at,
                    reason,
                    int(self_approved),
                ),
            )
            self._move(c, job.job_id, JobState.APPROVED, approver, f"approval {appr.approval_id}")
            self.audit(
                approver,
                "plan.approve",
                plan_id,
                "ok",
                {
                    "approval_id": appr.approval_id,
                    "plan_digest": plan.digest,
                    "self_approved": self_approved,
                    "audit_flag": "SELF_APPROVAL" if self_approved else "",
                },
                correlation_id,
                conn=c,
            )
            return appr

    def approvals_for(self, plan_id: str) -> list[Approval]:
        with self.read() as c:
            rows = c.execute(
                "SELECT * FROM approvals WHERE plan_id = ? ORDER BY approved_at", (plan_id,)
            ).fetchall()
        return [_approval(r) for r in rows]

    def get_approval(self, approval_id: str) -> Approval:
        with self.read() as c:
            row = c.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"approval {approval_id} not found")
        return _approval(row)

    def _request_execute(
        self,
        plan_id: str,
        actor: str,
        *,
        idempotency_key: str | None = None,
        approval_id: str | None = None,
        options: dict[str, Any] | None = None,
        correlation_id: str = "",
    ) -> Job:
        """Queue the plan's job for the worker, consuming its approval exactly once."""
        now_dt = self.clock.now()
        with self.tx() as c:
            if idempotency_key is not None:
                hit = c.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if hit is not None:
                    if hit["plan_id"] != plan_id or hit["executed_by"] != actor:
                        raise ReplayError(
                            "idempotency key already used for a different plan or identity"
                        )
                    return _job(hit)
            row = c.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"plan {plan_id} not found")
            plan = self._verified_plan(row)
            job = _job(c.execute("SELECT * FROM jobs WHERE plan_id = ?", (plan_id,)).fetchone())

            def refuse(exc: StoreError) -> StoreError:
                return exc  # audited by request_execute() after the rollback

            if job.execute_requested_at is not None:
                raise refuse(ReplayError(f"plan {plan_id} was already executed (job {job.job_id})"))
            if job.state is not JobState.APPROVED:
                raise refuse(ApprovalError(f"plan job is {job.state}, not APPROVED"))
            used: str | None = None
            if plan.approval_requirement != "none":
                q = "SELECT * FROM approvals WHERE plan_id = ? ORDER BY approved_at DESC"
                rows = c.execute(q, (plan_id,)).fetchall()
                cands = [_approval(r) for r in rows]
                if approval_id is not None:
                    cands = [a for a in cands if a.approval_id == approval_id]
                if not cands:
                    raise refuse(ApprovalError(f"no approval found for plan {plan_id}"))
                appr = cands[0]
                if appr.consumed_at is not None:
                    raise refuse(ReplayError(f"approval {appr.approval_id} already consumed"))
                if appr.plan_digest != plan.digest:
                    raise refuse(ApprovalError("approval is bound to a different plan digest"))
                if parse_iso(appr.expires_at) <= now_dt:
                    raise refuse(
                        ApprovalExpiredError(
                            f"approval {appr.approval_id} expired at {appr.expires_at}"
                        )
                    )
                cur = c.execute(
                    "UPDATE approvals SET consumed_at = ?, consumed_by_job = ? "
                    "WHERE approval_id = ? AND consumed_at IS NULL",
                    (iso(now_dt), job.job_id, appr.approval_id),
                )
                if cur.rowcount != 1:
                    raise refuse(ReplayError(f"approval {appr.approval_id} already consumed"))
                used = appr.approval_id
            c.execute(
                "UPDATE jobs SET execute_requested_at = ?, executed_by = ?, approval_id = ?, "
                "idempotency_key = ?, options_json = ?, updated_at = ? WHERE job_id = ?",
                (
                    iso(now_dt),
                    actor,
                    used,
                    idempotency_key,
                    json.dumps(options or {}, sort_keys=True),
                    iso(now_dt),
                    job.job_id,
                ),
            )
            self.audit(
                actor,
                "plan.execute",
                plan_id,
                "queued",
                {"job_id": job.job_id, "approval_id": used, "options": options or {}},
                correlation_id,
                conn=c,
            )
            return _job(c.execute("SELECT * FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone())

    # ------------------------------------------------------------------ jobs

    def get_job(self, job_id: str, conn: sqlite3.Connection | None = None) -> Job:
        """``conn``: read inside the caller's (``BEGIN IMMEDIATE``) transaction."""
        if conn is not None:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        else:
            with self.read() as c:
                row = c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"job {job_id} not found")
        return _job(row)

    def job_for_plan(self, plan_id: str) -> Job:
        with self.read() as c:
            row = c.execute("SELECT * FROM jobs WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"no job for plan {plan_id}")
        return _job(row)

    def list_jobs(self, limit: int = 50) -> list[Job]:
        with self.read() as c:
            rows = c.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_job(r) for r in rows]

    def transitions(self, job_id: str) -> list[dict[str, Any]]:
        with self.read() as c:
            rows = c.execute(
                "SELECT * FROM job_transitions WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def steps(self, job_id: str) -> list[dict[str, Any]]:
        with self.read() as c:
            rows = c.execute(
                "SELECT * FROM job_steps WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        return [dict(r) | {"detail": json.loads(r["detail_json"])} for r in rows]

    def _insert_transition(  # noqa: PLR0917
        self,
        c: sqlite3.Connection,
        job_id: str,
        src: JobState | None,
        dst: JobState,
        actor: str,
        reason: str,
    ) -> None:
        c.execute(
            "INSERT INTO job_transitions (job_id, from_state, to_state, at, actor, reason) "
            "VALUES (?,?,?,?,?,?)",
            (job_id, None if src is None else str(src), str(dst), self.now(), actor, reason),
        )

    def _move(
        self, c: sqlite3.Connection, job_id: str, dst: JobState, actor: str, reason: str
    ) -> JobState:
        row = c.execute("SELECT state FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"job {job_id} not found")
        src = JobState(row["state"])
        check_transition(src, dst)
        c.execute(
            "UPDATE jobs SET state = ?, updated_at = ? WHERE job_id = ? AND state = ?",
            (str(dst), self.now(), job_id, str(src)),
        )
        self._insert_transition(c, job_id, src, dst, actor, reason)
        return src

    def transition(
        self,
        job_id: str,
        dst: JobState,
        actor: str,
        reason: str = "",
        *,
        lease_owner: str | None = None,
    ) -> JobState:
        """Validated transition; with ``lease_owner`` it also asserts the lease is held."""
        with self.tx() as c:
            if lease_owner is not None:
                self._assert_lease(c, job_id, lease_owner)
            return self._move(c, job_id, dst, actor, reason)

    def _assert_lease(self, c: sqlite3.Connection, job_id: str, owner: str) -> None:
        row = c.execute(
            "SELECT lease_owner, lease_expires_at FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if (
            row is None
            or row["lease_owner"] != owner
            or row["lease_expires_at"] is None
            or parse_iso(row["lease_expires_at"]) <= self.clock.now()
        ):
            raise LeaseLostError(f"worker {owner} no longer holds the lease on job {job_id}")

    def assert_lease(self, job_id: str, owner: str) -> None:
        with self.read() as c:
            self._assert_lease(c, job_id, owner)

    def add_step(
        self,
        job_id: str,
        step: str,
        status: str,
        device: str = "",
        *,
        lease_owner: str | None = None,
        **detail: Any,
    ) -> None:
        """Append a step. Details are redacted here (store boundary, T18). With
        ``lease_owner`` the insert happens only while that worker holds the lease."""
        with self.tx() as c:
            if lease_owner is not None:
                self._assert_lease(c, job_id, lease_owner)
            c.execute(
                "INSERT INTO job_steps (job_id, at, device, step, status, detail_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    job_id,
                    self.now(),
                    device,
                    step,
                    status,
                    json.dumps(redact_obj(detail), sort_keys=True, default=str),
                ),
            )

    def set_write_phase(
        self, job_id: str, phase: str, step: str, *, lease_owner: str | None = None
    ) -> None:
        """Persist the restart point BEFORE a write ('in-flight') and AFTER verification.
        With ``lease_owner`` it is refused (LeaseLostError) unless that worker holds the
        lease, so a worker that lost its job cannot move the restart point."""
        if phase not in ("none", "in-flight", "verified"):
            raise ValueError(f"bad write phase {phase!r}")
        with self.tx() as c:
            if lease_owner is not None:
                self._assert_lease(c, job_id, lease_owner)
            c.execute(
                "UPDATE jobs SET write_phase = ?, last_safe_step = ?, updated_at = ? "
                "WHERE job_id = ?",
                (phase, step, self.now(), job_id),
            )

    def finish(
        self,
        job_id: str,
        result: dict[str, Any],
        evidence_path: str | None,
        *,
        evidence_manifest_sha256: str | None = None,
        lease_owner: str | None = None,
    ) -> None:
        """Record the result (redacted), evidence path and the bundle's manifest SHA-256
        (F8: a re-hashed bundle no longer matches the DB), and clear the lease."""
        with self.tx() as c:
            if lease_owner is not None:
                self._assert_lease(c, job_id, lease_owner)
            c.execute(
                "UPDATE jobs SET result_json = ?, evidence_path = ?, "
                "evidence_manifest_sha256 = COALESCE(?, evidence_manifest_sha256), "
                "lease_owner = NULL, lease_expires_at = NULL, updated_at = ? WHERE job_id = ?",
                (
                    json.dumps(redact_obj(result), sort_keys=True, default=str),
                    evidence_path,
                    evidence_manifest_sha256,
                    self.now(),
                    job_id,
                ),
            )

    def job_for_evidence(self, evidence_path: str) -> Job | None:
        """The job whose evidence bundle is ``evidence_path`` (exact path match)."""
        with self.read() as c:
            row = c.execute(
                "SELECT * FROM jobs WHERE evidence_path = ? ORDER BY updated_at DESC LIMIT 1",
                (evidence_path,),
            ).fetchone()
        return _job(row) if row is not None else None

    def request_cancel(self, job_id: str, actor: str, correlation_id: str = "") -> Job:
        with self.tx() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"job {job_id} not found")
            job = _job(row)
            if job.terminal:
                raise StoreError(f"job {job_id} already {job.state}")
            c.execute(
                "UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE job_id = ?",
                (self.now(), job_id),
            )
            if job.state in (
                JobState.CREATED,
                JobState.PLANNED,
                JobState.WAITING_APPROVAL,
            ) or (job.state is JobState.APPROVED and job.lease_owner is None):
                self._move(c, job_id, JobState.CANCELLED, actor, "cancelled before execution")
            self.audit(
                actor,
                "job.cancel",
                job_id,
                "ok",
                {"state_at_request": str(job.state)},
                correlation_id,
                conn=c,
            )
            return _job(c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())

    def expire_plans(self) -> list[str]:
        """Plans past expiry that were never queued: their jobs become STALE."""
        now = self.now()
        expired = []
        with self.tx() as c:
            rows = c.execute(
                "SELECT j.job_id FROM jobs j JOIN plans p ON p.plan_id = j.plan_id "
                "WHERE j.state IN (?, ?, ?) AND j.execute_requested_at IS NULL "
                "AND p.expires_at <= ?",
                (
                    str(JobState.PLANNED),
                    str(JobState.WAITING_APPROVAL),
                    str(JobState.APPROVED),
                    now,
                ),
            ).fetchall()
            for r in rows:
                self._move(
                    c, r["job_id"], JobState.STALE, "system", "plan expired before execution"
                )
                expired.append(r["job_id"])
        return expired

    # ------------------------------------------------------------------ worker lease

    def register_worker(self, worker_id: str, reap_after_s: float | None = None) -> None:
        """``reap_after_s``: mark workers whose heartbeat is older than that as stopped
        (crashed without a clean stop; there is one worker per DB). Their orphaned
        jobs are classified by the normal take-over path."""
        now = self.now()
        with self.tx() as c:
            if reap_after_s is not None:
                cutoff = iso(self.clock.now() - timedelta(seconds=reap_after_s))
                reaped = c.execute(
                    "UPDATE workers SET stopped_at = ? WHERE stopped_at IS NULL "
                    "AND heartbeat_at < ?",
                    (now, cutoff),
                ).rowcount
                if reaped:
                    self.audit(worker_id, "worker.reap", "", "ok", {"reaped": reaped}, conn=c)
            c.execute(
                "INSERT OR REPLACE INTO workers (worker_id, pid, host, started_at, heartbeat_at) "
                "VALUES (?,?,?,?,?)",
                (worker_id, os.getpid(), socket.gethostname(), now, now),
            )

    def worker_heartbeat(self, worker_id: str, stopped: bool = False) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE workers SET heartbeat_at = ?, stopped_at = ? WHERE worker_id = ?",
                (self.now(), self.now() if stopped else None, worker_id),
            )

    def claim_job(self, worker_id: str, lease_s: float) -> Job | None:
        now = self.now()
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM jobs WHERE kind IN ('change', 'remediation') AND state = ? "
                "AND execute_requested_at IS NOT NULL "
                "AND (lease_owner IS NULL OR lease_expires_at < ?) "
                "ORDER BY execute_requested_at LIMIT 1",
                (str(JobState.APPROVED), now),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE jobs SET lease_owner = ?, lease_expires_at = ?, heartbeat_at = ?, "
                "updated_at = ? WHERE job_id = ?",
                (worker_id, self._later(lease_s), now, now, row["job_id"]),
            )
            self.audit(worker_id, "job.claim", row["job_id"], conn=c)
            return _job(
                c.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
            )

    def heartbeat(self, job_id: str, worker_id: str, lease_s: float, lock_ttl_s: float) -> bool:
        """Extend the job lease and this job's device locks. False = lease lost."""
        now = self.now()
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET lease_expires_at = ?, heartbeat_at = ? "
                "WHERE job_id = ? AND lease_owner = ? AND lease_expires_at >= ?",
                (self._later(lease_s), now, job_id, worker_id, now),
            )
            if cur.rowcount != 1:
                return False
            c.execute(
                "UPDATE device_locks SET expires_at = ? WHERE holder_job_id = ? "
                "AND recovery_hold = 0 AND expires_at >= ?",
                (self._later(lock_ttl_s), job_id, now),
            )
            c.execute("UPDATE workers SET heartbeat_at = ? WHERE worker_id = ?", (now, worker_id))
            return True

    def orphaned_jobs(self) -> list[Job]:
        """Executing jobs whose lease expired (worker crashed / killed / lost lease)."""
        now = self.now()
        states = tuple(str(s) for s in EXECUTING)
        marks = ",".join("?" * len(states))
        with self.read() as c:
            rows = c.execute(
                f"SELECT * FROM jobs WHERE state IN ({marks}) "  # noqa: S608 (fixed placeholders)
                "AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
                (*states, now),
            ).fetchall()
        return [_job(r) for r in rows]

    def take_over(self, job_id: str, worker_id: str, lease_s: float) -> Job:
        """Claim an orphaned job for restart classification."""
        now = self.now()
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET lease_owner = ?, lease_expires_at = ?, heartbeat_at = ? "
                "WHERE job_id = ? AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
                (worker_id, self._later(lease_s), now, job_id, now),
            )
            if cur.rowcount != 1:
                raise LeaseLostError(f"job {job_id} was claimed by another worker")
            self.audit(worker_id, "job.take-over", job_id, conn=c)
            return _job(c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())

    # ------------------------------------------------------------------ device locks

    def acquire_locks(self, job_id: str, devices: list[str], ttl_s: float) -> dict[str, int]:
        """All-or-nothing, sorted order, one fencing token per device."""
        now = self.now()
        tokens: dict[str, int] = {}
        try:
            with self.tx() as c:
                for device in sorted(set(devices)):
                    row = c.execute(
                        "SELECT * FROM device_locks WHERE device = ?", (device,)
                    ).fetchone()
                    if row is not None and row["holder_job_id"] != job_id:
                        if row["recovery_hold"]:
                            raise LockUnavailableError(
                                f"{device} is held for RECOVERY by job {row['holder_job_id']}; "
                                "resolve it first (netops recovery resolve)"
                            )
                        if row["expires_at"] >= now:
                            raise LockUnavailableError(
                                f"{device} locked by job {row['holder_job_id']} "
                                f"until {row['expires_at']}"
                            )
                    c.execute("UPDATE fencing_counter SET value = value + 1 WHERE id = 1")
                    token = int(
                        c.execute("SELECT value FROM fencing_counter WHERE id = 1").fetchone()[0]
                    )
                    c.execute(
                        "INSERT INTO device_locks (device, holder_job_id, fencing_token, "
                        "acquired_at, expires_at, recovery_hold) VALUES (?,?,?,?,?,0) "
                        "ON CONFLICT(device) DO UPDATE SET holder_job_id = excluded.holder_job_id, "
                        "fencing_token = excluded.fencing_token, "
                        "acquired_at = excluded.acquired_at, "
                        "expires_at = excluded.expires_at, recovery_hold = 0",
                        (device, job_id, token, now, self._later(ttl_s)),
                    )
                    tokens[device] = token
                self.audit("worker", "locks.acquire", job_id, detail={"tokens": tokens}, conn=c)
        except LockUnavailableError as exc:
            self.bump_counter("lock_failures_total")
            self.audit("worker", "locks.acquire", job_id, "refused", {"reason": str(exc)})
            raise
        return tokens

    def check_fence(self, device: str, job_id: str, token: int) -> None:
        """Raise LockLostError unless ``job_id`` still holds ``device`` with ``token``."""
        with self.read() as c:
            row = c.execute("SELECT * FROM device_locks WHERE device = ?", (device,)).fetchone()
        ok = (
            row is not None
            and row["holder_job_id"] == job_id
            and int(row["fencing_token"]) == token
            and (row["recovery_hold"] or parse_iso(row["expires_at"]) > self.clock.now())
        )
        if not ok:
            self.bump_counter("lock_failures_total")
            held = dict(row) if row is not None else None
            raise LockLostError(
                f"fencing check failed for {device}: job {job_id} token {token}, lock row {held}"
            )

    def release_locks(self, job_id: str) -> None:
        with self.tx() as c:
            c.execute(
                "DELETE FROM device_locks WHERE holder_job_id = ? AND recovery_hold = 0", (job_id,)
            )

    def hold_for_recovery(self, job_id: str, devices: list[str]) -> None:
        """Keep the job's locks indefinitely: no new change may touch these devices."""
        with self.tx() as c:
            marks = ",".join("?" * len(devices))
            c.execute(
                f"DELETE FROM device_locks WHERE holder_job_id = ? "  # noqa: S608 (placeholders)
                f"AND device NOT IN ({marks})",
                (job_id, *devices),
            )
            c.execute(
                "UPDATE device_locks SET recovery_hold = 1 WHERE holder_job_id = ?", (job_id,)
            )
            for device in sorted(devices):
                c.execute("UPDATE fencing_counter SET value = value + 1 WHERE id = 1")
                token = int(
                    c.execute("SELECT value FROM fencing_counter WHERE id = 1").fetchone()[0]
                )
                c.execute(
                    "INSERT OR IGNORE INTO device_locks (device, holder_job_id, fencing_token, "
                    "acquired_at, expires_at, recovery_hold) VALUES (?,?,?,?,?,1)",
                    (device, job_id, token, self.now(), self.now()),
                )
            self.audit("worker", "locks.recovery-hold", job_id, detail={"devices": devices}, conn=c)

    def resolve_recovery(
        self,
        job_id: str,
        actor: str,
        note: str,
        *,
        resolution: dict[str, Any] | None = None,
    ) -> list[str]:
        """Operator resolution of a RECOVERY_REQUIRED job: release its recovery holds and
        annotate it (resolved_at/by + resolution record). The job stays terminal
        RECOVERY_REQUIRED (ADR-0011); only unresolved ones count towards
        ``netops_jobs_recovery_required``. Refused for any other state, or twice."""
        res = dict(resolution or {})
        res.setdefault("mode", "unverified")
        res["note"] = note
        with self.tx() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"job {job_id} not found")
            if row["state"] != str(JobState.RECOVERY_REQUIRED):
                raise StoreError(f"job {job_id} is {row['state']}, not RECOVERY_REQUIRED")
            if row["recovery_resolved_at"] is not None:
                raise StoreError(
                    f"job {job_id} already resolved at {row['recovery_resolved_at']} "
                    f"by {row['recovery_resolved_by']}"
                )
            rows = c.execute(
                "SELECT device FROM device_locks WHERE holder_job_id = ? AND recovery_hold = 1",
                (job_id,),
            ).fetchall()
            devices = [r["device"] for r in rows]
            res["released"] = devices
            c.execute(
                "DELETE FROM device_locks WHERE holder_job_id = ? AND recovery_hold = 1", (job_id,)
            )
            c.execute(
                "UPDATE jobs SET recovery_resolved_at = ?, recovery_resolved_by = ?, "
                "recovery_resolution_json = ? WHERE job_id = ?",
                (self.now(), actor, json.dumps(res, sort_keys=True, default=str), job_id),
            )
            detail = {"devices": devices, "note": note, "mode": res["mode"]}
            if res["mode"] == "forced":
                detail["audit_flag"] = "FORCED_RECOVERY_RESOLUTION"
                detail["reason"] = res.get("reason")
                detail["failed_checks"] = res.get("failed_checks")
            self.audit(actor, "recovery.resolve", job_id, "ok", detail, conn=c)
        return devices

    def locks(self) -> list[dict[str, Any]]:
        with self.read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM device_locks ORDER BY device")]

    def lock_view(self) -> list[dict[str, Any]]:
        """Read-only lock listing for operators: device, holder job (and its state),
        fencing token, acquired/expiry, and whether it is a recovery hold, live or an
        expired leftover row (which blocks nobody: acquire_locks ignores it)."""
        now = self.now()
        with self.read() as c:
            rows = c.execute(
                "SELECT l.device, l.holder_job_id, l.fencing_token, l.acquired_at, "
                "l.expires_at, l.recovery_hold, j.state AS holder_state "
                "FROM device_locks l LEFT JOIN jobs j ON j.job_id = l.holder_job_id "
                "ORDER BY l.device"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["recovery_hold"] = bool(d["recovery_hold"])
            if d["recovery_hold"]:
                d["status"] = "recovery-hold"  # never expires; netops recovery resolve
                d["expires_at"] = None
            elif d["expires_at"] >= now:
                d["status"] = "held"
            else:
                d["status"] = "expired"
            out.append(d)
        return out

    def recovery_holds(self) -> dict[str, str]:
        with self.read() as c:
            rows = c.execute(
                "SELECT device, holder_job_id FROM device_locks WHERE recovery_hold = 1"
            ).fetchall()
        return {r["device"]: r["holder_job_id"] for r in rows}

    # ------------------------------------------------------------------ validation runs

    def create_validation_run(
        self, suite: str, environment: str, actor: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        with self.tx() as c:
            if idempotency_key is not None:
                hit = c.execute(
                    "SELECT * FROM validation_runs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if hit is not None:
                    if (hit["suite"], hit["environment"], hit["requested_by"]) != (
                        suite,
                        environment,
                        actor,
                    ):
                        raise ReplayError(
                            "idempotency key already used for a different request "
                            "(suite, environment or identity differ)"
                        )
                    return dict(hit)
            run_id = new_id()
            c.execute(
                "INSERT INTO validation_runs (run_id, suite, environment, state, requested_by, "
                "idempotency_key, created_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, suite, environment, "queued", actor, idempotency_key, self.now()),
            )
            self.audit(actor, "validation.request", run_id, detail={"suite": suite}, conn=c)
            return dict(
                c.execute("SELECT * FROM validation_runs WHERE run_id = ?", (run_id,)).fetchone()
            )

    def reap_validation_runs(self) -> list[str]:
        """F17: runs left 'running' by a crashed worker (lease expired) end as 'error'.
        Not re-queued: a run that crashed its worker must not crash the next one."""
        now = self.now()
        with self.tx() as c:
            rows = c.execute(
                "SELECT run_id FROM validation_runs WHERE state = 'running' "
                "AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
                (now,),
            ).fetchall()
            ids = [r["run_id"] for r in rows]
            for run_id in ids:
                c.execute(
                    "UPDATE validation_runs SET state = 'error', finished_at = ?, "
                    "result_json = ?, lease_owner = NULL WHERE run_id = ?",
                    (
                        now,
                        json.dumps({"error": "abandoned: worker lease expired while running"}),
                        run_id,
                    ),
                )
                self.audit("worker", "validation.reap", run_id, "error", conn=c)
        return ids

    def claim_validation_run(self, worker_id: str, lease_s: float) -> dict[str, Any] | None:
        now = self.now()
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM validation_runs WHERE state = 'queued' ORDER BY created_at LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE validation_runs SET state = 'running', started_at = ?, lease_owner = ?, "
                "lease_expires_at = ? WHERE run_id = ?",
                (now, worker_id, self._later(lease_s), row["run_id"]),
            )
            return dict(
                c.execute(
                    "SELECT * FROM validation_runs WHERE run_id = ?", (row["run_id"],)
                ).fetchone()
            )

    def finish_validation_run(
        self, run_id: str, state: str, result: dict[str, Any], evidence_path: str | None
    ) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE validation_runs SET state = ?, finished_at = ?, result_json = ?, "
                "evidence_path = ?, lease_owner = NULL WHERE run_id = ?",
                (
                    state,
                    self.now(),
                    json.dumps(result, sort_keys=True, default=str),
                    evidence_path,
                    run_id,
                ),
            )

    def get_validation_run(self, run_id: str) -> dict[str, Any]:
        with self.read() as c:
            row = c.execute("SELECT * FROM validation_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"validation run {run_id} not found")
        d = dict(row)
        d["result"] = json.loads(d.pop("result_json")) if d.get("result_json") else None
        return d

    # ------------------------------------------------------------------ metrics

    def metrics_snapshot(self, stuck_after_s: float) -> dict[str, Any]:
        now_dt = self.clock.now()
        stuck_before = iso(now_dt - timedelta(seconds=stuck_after_s))
        now = iso(now_dt)
        states = tuple(str(s) for s in EXECUTING)
        marks = ",".join("?" * len(states))
        with self.read() as c:
            by_state = {
                r["state"]: r["n"]
                for r in c.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")
            }
            stuck = c.execute(
                f"SELECT COUNT(*) FROM jobs WHERE state IN ({marks}) "  # noqa: S608
                "AND (lease_expires_at IS NULL OR lease_expires_at < ? OR updated_at < ?)",
                (*states, now, stuck_before),
            ).fetchone()[0]
            active_locks = c.execute(
                "SELECT COUNT(*) FROM device_locks WHERE recovery_hold = 1 OR expires_at >= ?",
                (now,),
            ).fetchone()[0]
            lf = c.execute(
                "SELECT value FROM counters WHERE name = 'lock_failures_total'"
            ).fetchone()
            unresolved = c.execute(
                "SELECT COUNT(*) FROM jobs WHERE state = ? AND recovery_resolved_at IS NULL",
                (str(JobState.RECOVERY_REQUIRED),),
            ).fetchone()[0]
            hb = c.execute(
                "SELECT MAX(heartbeat_at) FROM workers WHERE stopped_at IS NULL"
            ).fetchone()[0]
            terminal = tuple(str(s) for s in TERMINAL)
            tmarks = ",".join("?" * len(terminal))
            pending = c.execute(
                f"SELECT COUNT(*) FROM jobs WHERE execute_requested_at IS NOT NULL "  # noqa: S608
                f"AND state NOT IN ({tmarks})",
                terminal,
            ).fetchone()[0]
            pending += c.execute(
                "SELECT COUNT(*) FROM validation_runs WHERE state IN ('queued', 'running')"
            ).fetchone()[0]
        return {
            "jobs_by_state": by_state,
            "jobs_stuck": int(stuck),
            "jobs_recovery_required": int(unresolved),
            "active_locks": int(active_locks),
            "lock_failures_total": int(lf[0]) if lf else 0,
            "worker_heartbeat": parse_iso(hb).timestamp() if hb else 0.0,
            # A worker is needed now: queued/executing jobs or validation runs. An idle,
            # intentionally stopped worker (the lab's normal state) is not "down".
            "worker_expected": int(pending > 0),
            "worker_work_pending": int(pending),
        }
