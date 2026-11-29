"""Durable alert/incident state in the same SQLite WAL store as jobs (ADR-0011).

Tables (created idempotently next to the job tables):

* ``webhook_deliveries`` (append-only): every accepted/replayed delivery, with the
  SHA-256 of the raw body. A byte-identical body seen before is a replay: recorded,
  counted, not processed again (Alertmanager retries resend identical bodies).
* ``alert_events`` (append-only): every alert event received, with its T12 dedup key
  (fingerprint + status + startsAt) and the outcome the ingest rule assigned.
* ``alerts``: one row per alert *episode* (fingerprint, startsAt). Status may only move
  firing -> resolved (trigger); identity columns are immutable.
* ``incidents`` + ``incident_transitions`` (append-only, validated edges) +
  ``incident_events`` (append-only notes: alert attached, diagnosis, plan, approval,
  job progress) + ``incident_alerts`` (append-only membership) + ``diagnoses``
  (append-only). At most one non-CLOSED incident per correlation key (partial unique
  index).
* ``maintenance_windows``: declared maintenance (diagnosis cause MAINTENANCE).

Out-of-order / replay rule (documented in the Slice G evidence):

1. An event whose dedup key was already recorded is a duplicate: recorded, no effect.
2. Episode = (fingerprint, startsAt). ``resolved`` is terminal for an episode.
3. ``firing`` for a resolved episode (stale firing after resolved) is ignored.
4. ``resolved`` for an unknown episode (resolved before firing) records the episode
   as resolved and opens no incident; a later ``firing`` for it is then stale (3).
5. ``firing`` whose startsAt is older than the newest known episode of the same
   fingerprint is a stale older episode: ignored.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from netops360.clock import iso, parse_iso
from netops360.incidents.correlate import DEVICE_SCOPED, Domain
from netops360.incidents.models import (
    ACTIVE,
    AmAlert,
    AmWebhook,
    IncidentState,
    check_incident_transition,
)
from netops360.jobs.store import JobStore, NotFoundError, StoreError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    principal TEXT NOT NULL,
    source TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    alerts INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    replay_of INTEGER,
    correlation_id TEXT NOT NULL DEFAULT '',
    body_json TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS webhook_deliveries_sha ON webhook_deliveries(body_sha256);
CREATE TRIGGER IF NOT EXISTS deliveries_no_update BEFORE UPDATE ON webhook_deliveries
BEGIN SELECT RAISE(ABORT, 'webhook_deliveries is append-only'); END;
CREATE TRIGGER IF NOT EXISTS deliveries_no_delete BEFORE DELETE ON webhook_deliveries
BEGIN SELECT RAISE(ABORT, 'webhook_deliveries is append-only'); END;

CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    delivery_id INTEGER NOT NULL REFERENCES webhook_deliveries(id),
    fingerprint TEXT NOT NULL,
    alertname TEXT NOT NULL,
    status TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT,
    dedup_key TEXT NOT NULL,
    outcome TEXT NOT NULL,
    incident_id TEXT,
    labels_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alert_events_key ON alert_events(dedup_key);
CREATE TRIGGER IF NOT EXISTS alert_events_no_update BEFORE UPDATE ON alert_events
BEGIN SELECT RAISE(ABORT, 'alert_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS alert_events_no_delete BEFORE DELETE ON alert_events
BEGIN SELECT RAISE(ABORT, 'alert_events is append-only'); END;

CREATE TABLE IF NOT EXISTS alerts (
    fingerprint TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    alertname TEXT NOT NULL,
    labels_json TEXT NOT NULL,
    annotations_json TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    resolved_at TEXT,
    ends_at TEXT,
    incident_id TEXT,
    PRIMARY KEY (fingerprint, starts_at)
);
CREATE TRIGGER IF NOT EXISTS alerts_lifecycle BEFORE UPDATE ON alerts
WHEN OLD.status = 'resolved'
  OR NEW.fingerprint IS NOT OLD.fingerprint OR NEW.starts_at IS NOT OLD.starts_at
  OR NEW.alertname IS NOT OLD.alertname OR NEW.labels_json IS NOT OLD.labels_json
  OR NEW.first_seen_at IS NOT OLD.first_seen_at
  OR (OLD.incident_id IS NOT NULL AND NEW.incident_id IS NOT OLD.incident_id)
  OR NEW.status NOT IN ('firing', 'resolved')
BEGIN SELECT RAISE(ABORT, 'alert episodes only move firing -> resolved'); END;
CREATE TRIGGER IF NOT EXISTS alerts_no_delete BEFORE DELETE ON alerts
BEGIN SELECT RAISE(ABORT, 'alerts are append-only'); END;

CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    correlation_key TEXT NOT NULL,
    domain_kind TEXT NOT NULL,
    link TEXT,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    devices_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    first_alert_starts_at TEXT,
    cause TEXT,
    remediation_action TEXT,
    plan_id TEXT,
    job_id TEXT,
    diag_owner TEXT,
    diag_until TEXT,
    resolved_at TEXT,
    closed_at TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    acked_at TEXT,
    acked_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS incidents_one_open_per_key
    ON incidents(environment, correlation_key) WHERE state != 'CLOSED';
CREATE TRIGGER IF NOT EXISTS incidents_closed_final BEFORE UPDATE ON incidents
WHEN OLD.state = 'CLOSED'
BEGIN SELECT RAISE(ABORT, 'closed incidents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS incidents_no_delete BEFORE DELETE ON incidents
BEGIN SELECT RAISE(ABORT, 'incidents are never deleted'); END;

CREATE TABLE IF NOT EXISTS incident_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER IF NOT EXISTS inc_transitions_no_update BEFORE UPDATE ON incident_transitions
BEGIN SELECT RAISE(ABORT, 'incident_transitions is append-only'); END;
CREATE TRIGGER IF NOT EXISTS inc_transitions_no_delete BEFORE DELETE ON incident_transitions
BEGIN SELECT RAISE(ABORT, 'incident_transitions is append-only'); END;

CREATE TABLE IF NOT EXISTS incident_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id),
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TRIGGER IF NOT EXISTS inc_events_no_update BEFORE UPDATE ON incident_events
BEGIN SELECT RAISE(ABORT, 'incident_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS inc_events_no_delete BEFORE DELETE ON incident_events
BEGIN SELECT RAISE(ABORT, 'incident_events is append-only'); END;

CREATE TABLE IF NOT EXISTS incident_alerts (
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id),
    fingerprint TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    attached_at TEXT NOT NULL,
    PRIMARY KEY (incident_id, fingerprint, starts_at)
);
CREATE TRIGGER IF NOT EXISTS inc_alerts_no_update BEFORE UPDATE ON incident_alerts
BEGIN SELECT RAISE(ABORT, 'incident_alerts is append-only'); END;
CREATE TRIGGER IF NOT EXISTS inc_alerts_no_delete BEFORE DELETE ON incident_alerts
BEGIN SELECT RAISE(ABORT, 'incident_alerts is append-only'); END;

CREATE TABLE IF NOT EXISTS diagnoses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id),
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    cause TEXT NOT NULL,
    action TEXT,
    target_device TEXT,
    summary TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    evidence_path TEXT
);
CREATE TRIGGER IF NOT EXISTS diagnoses_no_update BEFORE UPDATE ON diagnoses
BEGIN SELECT RAISE(ABORT, 'diagnoses is append-only'); END;
CREATE TRIGGER IF NOT EXISTS diagnoses_no_delete BEFORE DELETE ON diagnoses
BEGIN SELECT RAISE(ABORT, 'diagnoses is append-only'); END;

CREATE TABLE IF NOT EXISTS maintenance_windows (
    window_id TEXT PRIMARY KEY,
    devices_json TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TRIGGER IF NOT EXISTS maintenance_end_once BEFORE UPDATE ON maintenance_windows
WHEN OLD.ended_at IS NOT NULL OR NEW.window_id IS NOT OLD.window_id
  OR NEW.devices_json IS NOT OLD.devices_json OR NEW.starts_at IS NOT OLD.starts_at
  OR NEW.reason IS NOT OLD.reason OR NEW.created_by IS NOT OLD.created_by
BEGIN SELECT RAISE(ABORT, 'maintenance windows may only be ended, once'); END;
"""

APPLIED = ("new_firing", "resolved")
IGNORED = (
    "duplicate",
    "stale_firing_after_resolved",
    "stale_firing_older_episode",
    "resolved_without_firing",
)


class IncidentConflictError(StoreError):
    """The incident is not in a state that allows the requested operation."""


@dataclass(frozen=True)
class AlertOutcome:
    fingerprint: str
    alertname: str
    status: str
    starts_at: str
    outcome: str
    incident_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class IngestResult:
    delivery_id: int
    outcome: str  # accepted | replay
    alerts: list[AlertOutcome]
    replay_of: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "outcome": self.outcome,
            "replay_of": self.replay_of,
            "alerts": [a.as_dict() for a in self.alerts],
        }


def new_incident_id() -> str:
    return uuid.uuid4().hex


def _j(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


DomainFn = Any  # Callable[[dict[str, str]], Domain] (kept loose to avoid a gen import here)


class IncidentStore:
    def __init__(self, jobs: JobStore) -> None:
        self.jobs = jobs
        self.init()

    def init(self) -> IncidentStore:
        conn = self.jobs._connect()
        try:
            conn.executescript(_SCHEMA)
            have = {r[1] for r in conn.execute("PRAGMA table_info(incidents)")}
            for col in ("acked_at", "acked_by"):  # additive migration (older DBs)
                if col not in have:
                    conn.execute(f"ALTER TABLE incidents ADD COLUMN {col} TEXT")
        finally:
            conn.close()
        return self

    def now(self) -> str:
        return self.jobs.now()

    # ------------------------------------------------------------------ ingest

    def ingest(
        self,
        payload: AmWebhook,
        *,
        body_sha256: str,
        principal: str,
        raw_body: str | None = None,
        source: str,
        domain_fn: DomainFn,
        environment: str,
        correlation_id: str = "",
    ) -> IngestResult:
        with self.jobs.tx() as c:
            first = c.execute(
                "SELECT id FROM webhook_deliveries WHERE body_sha256 = ? AND outcome = 'accepted' "
                "ORDER BY id LIMIT 1",
                (body_sha256,),
            ).fetchone()
            now = self.now()
            outcome = "replay" if first is not None else "accepted"
            cur = c.execute(
                "INSERT INTO webhook_deliveries (received_at, principal, source, body_sha256, "
                "group_key, status, alerts, outcome, replay_of, correlation_id, body_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    principal,
                    source,
                    body_sha256,
                    payload.groupKey[:512],
                    payload.status,
                    len(payload.alerts),
                    outcome,
                    first["id"] if first is not None else None,
                    correlation_id,
                    raw_body if first is None else None,
                ),
            )
            delivery_id = int(cur.lastrowid or 0)
            self.jobs.bump_counter("webhook_received_total", c)
            if first is not None:
                for _ in payload.alerts:
                    self.jobs.bump_counter("webhook_deduplicated_total", c)
                self.jobs.audit(
                    principal,
                    "webhook.replay",
                    str(delivery_id),
                    "noop",
                    {"replay_of": first["id"], "body_sha256": body_sha256},
                    correlation_id,
                    conn=c,
                )
                return IngestResult(delivery_id, "replay", [], replay_of=int(first["id"]))
            results = [
                self._ingest_alert(c, a, delivery_id, domain_fn, environment)
                for a in payload.alerts
            ]
            for r in results:
                if r.outcome not in APPLIED:
                    self.jobs.bump_counter("webhook_deduplicated_total", c)
                self.jobs.bump_counter(f"alert_events_total:{r.outcome}", c)
            return IngestResult(delivery_id, "accepted", results)

    def deliveries(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.jobs.read() as c:
            rows = c.execute(
                "SELECT * FROM webhook_deliveries ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def alert_events(self, delivery_id: int | None = None) -> list[dict[str, Any]]:
        with self.jobs.read() as c:
            if delivery_id is None:
                rows = c.execute("SELECT * FROM alert_events ORDER BY id").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM alert_events WHERE delivery_id = ? ORDER BY id", (delivery_id,)
                ).fetchall()
        return [dict(r) for r in rows]

    def record_rejection(self, reason: str, amount: int = 1) -> None:
        self.jobs.bump_counter(f"webhook_rejected_total:{reason}", amount=amount)

    def _ingest_alert(
        self,
        c: sqlite3.Connection,
        a: AmAlert,
        delivery_id: int,
        domain_fn: DomainFn,
        environment: str,
    ) -> AlertOutcome:
        key = a.dedup_key()
        starts = a.starts_at
        now = self.now()
        incident_id: str | None = None
        seen = c.execute(
            "SELECT 1 FROM alert_events WHERE dedup_key = ? LIMIT 1", (key,)
        ).fetchone()
        episode = c.execute(
            "SELECT * FROM alerts WHERE fingerprint = ? AND starts_at = ?", (a.fingerprint, starts)
        ).fetchone()
        if seen is not None:
            outcome = "duplicate"
            incident_id = episode["incident_id"] if episode is not None else None
        elif a.status == "firing":
            newest = c.execute(
                "SELECT MAX(starts_at) FROM alerts WHERE fingerprint = ?", (a.fingerprint,)
            ).fetchone()[0]
            if episode is not None and episode["status"] == "resolved":
                outcome = "stale_firing_after_resolved"
                incident_id = episode["incident_id"]
            elif episode is None and newest is not None and newest > starts:
                outcome = "stale_firing_older_episode"
            elif episode is not None:  # firing twice with a different key cannot happen
                outcome = "duplicate"
                incident_id = episode["incident_id"]
            else:
                c.execute(
                    "INSERT INTO alerts (fingerprint, starts_at, alertname, labels_json, "
                    "annotations_json, status, first_seen_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        a.fingerprint,
                        starts,
                        a.alertname,
                        _j(a.labels),
                        _j(a.annotations),
                        "firing",
                        now,
                    ),
                )
                incident_id = self._attach(c, a, domain_fn(a.labels), environment)
                c.execute(
                    "UPDATE alerts SET incident_id = ? WHERE fingerprint = ? AND starts_at = ?",
                    (incident_id, a.fingerprint, starts),
                )
                outcome = "new_firing"
        elif episode is None:
            c.execute(
                "INSERT INTO alerts (fingerprint, starts_at, alertname, labels_json, "
                "annotations_json, status, first_seen_at, resolved_at, ends_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    a.fingerprint,
                    starts,
                    a.alertname,
                    _j(a.labels),
                    _j(a.annotations),
                    "resolved",
                    now,
                    now,
                    a.ends_at,
                ),
            )
            outcome = "resolved_without_firing"
        elif episode["status"] == "firing":
            c.execute(
                "UPDATE alerts SET status = 'resolved', resolved_at = ?, ends_at = ? "
                "WHERE fingerprint = ? AND starts_at = ?",
                (now, a.ends_at, a.fingerprint, starts),
            )
            incident_id = episode["incident_id"]
            outcome = "resolved"
            if incident_id:
                self._event(
                    c,
                    incident_id,
                    "alertmanager",
                    "alert-resolved",
                    {"alertname": a.alertname, "fingerprint": a.fingerprint, "ends_at": a.ends_at},
                )
        else:
            outcome = "duplicate"
            incident_id = episode["incident_id"]
        c.execute(
            "INSERT INTO alert_events (received_at, delivery_id, fingerprint, alertname, status, "
            "starts_at, ends_at, dedup_key, outcome, incident_id, labels_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                now,
                delivery_id,
                a.fingerprint,
                a.alertname,
                a.status,
                starts,
                a.ends_at,
                key,
                outcome,
                incident_id,
                _j(a.labels),
            ),
        )
        return AlertOutcome(a.fingerprint, a.alertname, a.status, starts, outcome, incident_id)

    def _open_incidents(self, c: sqlite3.Connection) -> list[sqlite3.Row]:
        return c.execute(
            "SELECT * FROM incidents WHERE state != 'CLOSED' ORDER BY created_at"
        ).fetchall()

    def _attach(self, c: sqlite3.Connection, a: AmAlert, dom: Domain, environment: str) -> str:
        """Correlate one new firing episode into an incident (see correlate.py rules)."""
        target: sqlite3.Row | None = c.execute(
            "SELECT * FROM incidents WHERE correlation_key = ? AND state != 'CLOSED' "
            "AND environment = ?",
            (dom.key, environment),
        ).fetchone()
        rule = "same-domain"
        if target is None and dom.devices:
            for inc in self._open_incidents(c):
                if inc["environment"] != environment:
                    continue
                devs = set(json.loads(inc["devices_json"]))
                if a.alertname in DEVICE_SCOPED and dom.devices[0] in devs:
                    target, rule = inc, "device-scoped-joins-incident-involving-device"
                    break
                if (
                    dom.kind == "link"
                    and inc["domain_kind"] == "device"
                    and devs & set(dom.devices)
                ):
                    target, rule = inc, "link-joins-device-incident"
                    break
        now = self.now()
        if target is None:
            iid = new_incident_id()
            c.execute(
                "INSERT INTO incidents (incident_id, environment, correlation_key, domain_kind, "
                "link, title, state, devices_json, created_at, updated_at, first_alert_starts_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    iid,
                    environment,
                    dom.key,
                    dom.kind,
                    dom.link,
                    dom.title,
                    str(IncidentState.OPEN),
                    _j(sorted(dom.devices)),
                    now,
                    now,
                    a.starts_at,
                ),
            )
            c.execute(
                "INSERT INTO incident_transitions (incident_id, from_state, to_state, at, actor, "
                "reason) VALUES (?,?,?,?,?,?)",
                (iid, None, str(IncidentState.OPEN), now, "alertmanager", f"{a.alertname} firing"),
            )
            self.jobs.audit(
                "alertmanager",
                "incident.open",
                iid,
                "ok",
                {"key": dom.key, "alert": a.alertname, "labels": a.labels},
                conn=c,
            )
            rule = "new-incident"
        else:
            iid = str(target["incident_id"])
            merged = sorted(set(json.loads(target["devices_json"])) | set(dom.devices))
            first = target["first_alert_starts_at"]
            c.execute(
                "UPDATE incidents SET devices_json = ?, updated_at = ?, "
                "first_alert_starts_at = ? WHERE incident_id = ?",
                (_j(merged), now, min(first, a.starts_at) if first else a.starts_at, iid),
            )
        c.execute(
            "INSERT OR IGNORE INTO incident_alerts (incident_id, fingerprint, starts_at, "
            "attached_at) VALUES (?,?,?,?)",
            (iid, a.fingerprint, a.starts_at, now),
        )
        self._event(
            c,
            iid,
            "alertmanager",
            "alert-attached",
            {
                "alertname": a.alertname,
                "fingerprint": a.fingerprint,
                "starts_at": a.starts_at,
                "labels": a.labels,
                "domain": dom.key,
                "rule": rule,
            },
        )
        return iid

    # ------------------------------------------------------------------ incidents

    def _event(
        self, c: sqlite3.Connection, iid: str, actor: str, kind: str, detail: dict[str, Any]
    ) -> None:
        c.execute(
            "INSERT INTO incident_events (incident_id, at, actor, kind, detail_json) "
            "VALUES (?,?,?,?,?)",
            (iid, self.now(), actor, kind, _j(detail)),
        )

    def event(self, iid: str, actor: str, kind: str, detail: dict[str, Any]) -> None:
        with self.jobs.tx() as c:
            self._event(c, iid, actor, kind, detail)

    def _row(self, c: sqlite3.Connection, iid: str) -> sqlite3.Row:
        row = c.execute("SELECT * FROM incidents WHERE incident_id = ?", (iid,)).fetchone()
        if row is None:
            raise NotFoundError(f"incident {iid} not found")
        return row  # type: ignore[no-any-return]

    def _move(
        self,
        c: sqlite3.Connection,
        iid: str,
        dst: IncidentState,
        actor: str,
        reason: str,
        **fields: Any,
    ) -> IncidentState:
        row = self._row(c, iid)
        src = IncidentState(row["state"])
        check_incident_transition(src, dst)
        now = self.now()
        sets = ["state = ?", "updated_at = ?"]
        vals: list[Any] = [str(dst), now]
        if dst is IncidentState.RESOLVED:
            sets.append("resolved_at = ?")
            vals.append(now)
        if dst is IncidentState.CLOSED:
            sets.append("closed_at = ?")
            vals.append(now)
        if dst is not IncidentState.DIAGNOSING:
            sets += ["diag_owner = NULL", "diag_until = NULL"]
        for k, v in fields.items():
            sets.append(f"{k} = ?")
            vals.append(_j(v) if k == "evidence_json" else v)
        cur = c.execute(
            f"UPDATE incidents SET {', '.join(sets)} "  # noqa: S608 (fixed column names)
            "WHERE incident_id = ? AND state = ?",
            (*vals, iid, str(src)),
        )
        if cur.rowcount != 1:
            raise IncidentConflictError(f"incident {iid} changed concurrently")
        c.execute(
            "INSERT INTO incident_transitions (incident_id, from_state, to_state, at, actor, "
            "reason) VALUES (?,?,?,?,?,?)",
            (iid, str(src), str(dst), now, actor, reason),
        )
        self.jobs.audit(
            actor,
            "incident.transition",
            iid,
            "ok",
            {"from": src, "to": dst, "reason": reason},
            conn=c,
        )
        return src

    def transition(
        self, iid: str, dst: IncidentState, actor: str, reason: str, **fields: Any
    ) -> IncidentState:
        with self.jobs.tx() as c:
            return self._move(c, iid, dst, actor, reason, **fields)

    # ------------------------------------------------------------------ operator actions

    def acknowledge(self, iid: str, actor: str, note: str = "") -> dict[str, Any]:
        """Record that a human owns the incident. Not a state change; audited.
        Idempotent: a second ack keeps the first acknowledger. Refused once CLOSED."""
        with self.jobs.tx() as c:
            row = self._row(c, iid)
            if row["state"] == IncidentState.CLOSED:
                raise IncidentConflictError(f"incident {iid} is CLOSED; nothing to acknowledge")
            if row["acked_at"] is not None:
                return {
                    "incident_id": iid,
                    "acked_at": row["acked_at"],
                    "acked_by": row["acked_by"],
                    "already": True,
                }
            now = self.now()
            c.execute(
                "UPDATE incidents SET acked_at = ?, acked_by = ?, updated_at = ? "
                "WHERE incident_id = ? AND acked_at IS NULL",
                (now, actor, now, iid),
            )
            self._event(c, iid, actor, "acknowledged", {"note": note})
            self.jobs.audit(
                actor, "incident.ack", iid, "ok", {"state": row["state"], "note": note}, conn=c
            )
            return {"incident_id": iid, "acked_at": now, "acked_by": actor, "already": False}

    MANUAL_CLOSE_FROM = frozenset({IncidentState.RESOLVED, IncidentState.ESCALATED})

    def close_manually(self, iid: str, actor: str, reason: str) -> IncidentState:
        """Operator close, only from RESOLVED or ESCALATED (never while a remediation
        may be in flight or a plan awaits approval). Audited and flagged."""
        if not reason.strip():
            raise ValueError("a close reason is required")
        with self.jobs.tx() as c:
            row = self._row(c, iid)
            st = IncidentState(row["state"])
            if st not in self.MANUAL_CLOSE_FROM:
                raise IncidentConflictError(
                    f"incident {iid} is {st}; manual close is only allowed from RESOLVED or "
                    "ESCALATED"
                )
            firing = [s for s in self._member_alert_states(c, iid) if s != "resolved"]
            self._move(c, iid, IncidentState.CLOSED, actor, f"manual close: {reason}")
            detail = {"from": str(st), "reason": reason, "alerts_still_firing": len(firing)}
            self._event(c, iid, actor, "manual-close", detail)
            self.jobs.audit(
                actor,
                "incident.close",
                iid,
                "ok",
                {**detail, "audit_flag": "MANUAL_INCIDENT_CLOSE"},
                conn=c,
            )
            return st

    def claim_diagnosis(self, iid: str, actor: str, lease_s: float) -> IncidentState:
        """OPEN/ESCALATED -> DIAGNOSING (or re-claim an expired DIAGNOSING lease)."""
        until = iso(self.jobs.clock.now() + timedelta(seconds=lease_s))
        with self.jobs.tx() as c:
            row = self._row(c, iid)
            st = IncidentState(row["state"])
            if st is IncidentState.DIAGNOSING:
                if row["diag_until"] and parse_iso(row["diag_until"]) > self.jobs.clock.now():
                    raise IncidentConflictError(
                        f"incident {iid} is being diagnosed by {row['diag_owner']}"
                    )
                c.execute(
                    "UPDATE incidents SET diag_owner = ?, diag_until = ?, updated_at = ? "
                    "WHERE incident_id = ?",
                    (actor, until, self.now(), iid),
                )
                self._event(c, iid, actor, "diagnosis-reclaimed", {})
                return st
            if st not in (IncidentState.OPEN, IncidentState.ESCALATED):
                raise IncidentConflictError(f"incident {iid} is {st}; cannot (re)diagnose")
            self._move(
                c,
                iid,
                IncidentState.DIAGNOSING,
                actor,
                "diagnosis started",
                diag_owner=actor,
                diag_until=until,
            )
            return st

    def release_diagnosis(self, iid: str) -> None:
        """Let a later propose re-claim DIAGNOSING immediately (diagnosis finished)."""
        with self.jobs.tx() as c:
            c.execute(
                "UPDATE incidents SET diag_until = ? WHERE incident_id = ? AND state = ?",
                (self.now(), iid, str(IncidentState.DIAGNOSING)),
            )

    def record_diagnosis(
        self,
        iid: str,
        actor: str,
        *,
        cause: str,
        action: str | None,
        target_device: str | None,
        summary: str,
        detail: dict[str, Any],
        evidence_path: str | None,
    ) -> int:
        with self.jobs.tx() as c:
            cur = c.execute(
                "INSERT INTO diagnoses (incident_id, at, actor, cause, action, target_device, "
                "summary, detail_json, evidence_path) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    iid,
                    self.now(),
                    actor,
                    cause,
                    action,
                    target_device,
                    summary,
                    _j(detail),
                    evidence_path,
                ),
            )
            c.execute(
                "UPDATE incidents SET cause = ?, remediation_action = ?, updated_at = ? "
                "WHERE incident_id = ?",
                (cause, action, self.now(), iid),
            )
            self._event(
                c,
                iid,
                actor,
                "diagnosis",
                {"cause": cause, "action": action, "summary": summary, "evidence": evidence_path},
            )
            return int(cur.lastrowid or 0)

    def latest_event(self, iid: str, kind: str) -> dict[str, Any] | None:
        with self.jobs.read() as c:
            row = c.execute(
                "SELECT detail_json FROM incident_events WHERE incident_id = ? AND kind = ? "
                "ORDER BY id DESC LIMIT 1",
                (iid, kind),
            ).fetchone()
        return None if row is None else dict(json.loads(row[0]))

    def latest_diagnosis(self, iid: str) -> dict[str, Any] | None:
        with self.jobs.read() as c:
            row = c.execute(
                "SELECT * FROM diagnoses WHERE incident_id = ? ORDER BY id DESC LIMIT 1", (iid,)
            ).fetchone()
        if row is None:
            return None
        return dict(row) | {"detail": json.loads(row["detail_json"])}

    def get(self, iid: str) -> dict[str, Any]:
        with self.jobs.read() as c:
            row = self._row(c, iid)
            return self._full(c, row)

    def _full(self, c: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        iid = row["incident_id"]
        d = dict(row)
        d["devices"] = json.loads(d.pop("devices_json"))
        d["evidence"] = json.loads(d.pop("evidence_json") or "{}")
        d["transitions"] = [
            dict(r)
            for r in c.execute(
                "SELECT from_state, to_state, at, actor, reason FROM incident_transitions "
                "WHERE incident_id = ? ORDER BY id",
                (iid,),
            )
        ]
        d["events"] = [
            dict(r) | {"detail": json.loads(r["detail_json"])}
            for r in c.execute(
                "SELECT at, actor, kind, detail_json FROM incident_events WHERE incident_id = ? "
                "ORDER BY id",
                (iid,),
            )
        ]
        for e in d["events"]:
            e.pop("detail_json", None)
        d["alerts"] = [
            {
                "fingerprint": r["fingerprint"],
                "alertname": r["alertname"],
                "labels": json.loads(r["labels_json"]),
                "status": r["status"],
                "starts_at": r["starts_at"],
                "first_seen_at": r["first_seen_at"],
                "resolved_at": r["resolved_at"],
                "ends_at": r["ends_at"],
            }
            for r in c.execute(
                "SELECT a.* FROM incident_alerts m JOIN alerts a ON a.fingerprint = m.fingerprint "
                "AND a.starts_at = m.starts_at WHERE m.incident_id = ? ORDER BY a.starts_at",
                (iid,),
            )
        ]
        d["diagnoses"] = [
            dict(r) | {"detail": json.loads(r["detail_json"])}
            for r in c.execute("SELECT * FROM diagnoses WHERE incident_id = ? ORDER BY id", (iid,))
        ]
        for dg in d["diagnoses"]:
            dg.pop("detail_json", None)
        d["timings"] = incident_timings(d)
        return d

    def list_incidents(self, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.jobs.read() as c:
            if state == "active":
                rows = c.execute(
                    "SELECT * FROM incidents WHERE state != 'CLOSED' ORDER BY created_at DESC "
                    "LIMIT ?",
                    (limit,),
                ).fetchall()
            elif state:
                rows = c.execute(
                    "SELECT * FROM incidents WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                    (state, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM incidents ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            out = []
            for r in rows:
                n_firing = c.execute(
                    "SELECT COUNT(*) FROM incident_alerts m JOIN alerts a ON "
                    "a.fingerprint = m.fingerprint AND a.starts_at = m.starts_at "
                    "WHERE m.incident_id = ? AND a.status = 'firing'",
                    (r["incident_id"],),
                ).fetchone()[0]
                n_all = c.execute(
                    "SELECT COUNT(*) FROM incident_alerts WHERE incident_id = ?",
                    (r["incident_id"],),
                ).fetchone()[0]
                d = dict(r)
                d["devices"] = json.loads(d.pop("devices_json"))
                d.pop("evidence_json", None)
                d["alerts_firing"], d["alerts_total"] = int(n_firing), int(n_all)
                out.append(d)
        return out

    def by_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.jobs.read() as c:
            row = c.execute("SELECT * FROM incidents WHERE plan_id = ?", (plan_id,)).fetchone()
            return None if row is None else self._full(c, row)

    def by_job(self, job_id: str) -> dict[str, Any] | None:
        with self.jobs.read() as c:
            row = c.execute("SELECT * FROM incidents WHERE job_id = ?", (job_id,)).fetchone()
            return None if row is None else dict(row)

    def active_rows(self) -> list[dict[str, Any]]:
        with self.jobs.read() as c:
            return [dict(r) for r in self._open_incidents(c)]

    def member_alert_states(self, iid: str, conn: sqlite3.Connection | None = None) -> list[str]:
        if conn is not None:
            return self._member_alert_states(conn, iid)
        with self.jobs.read() as c:
            return self._member_alert_states(c, iid)

    @staticmethod
    def _member_alert_states(c: sqlite3.Connection, iid: str) -> list[str]:
        return [
            r[0]
            for r in c.execute(
                "SELECT a.status FROM incident_alerts m JOIN alerts a ON "
                "a.fingerprint = m.fingerprint AND a.starts_at = m.starts_at "
                "WHERE m.incident_id = ?",
                (iid,),
            )
        ]

    def firing_alerts(self, iid: str) -> list[dict[str, Any]]:
        with self.jobs.read() as c:
            return [
                {"alertname": r["alertname"], "labels": json.loads(r["labels_json"])}
                for r in c.execute(
                    "SELECT a.* FROM incident_alerts m JOIN alerts a ON "
                    "a.fingerprint = m.fingerprint AND a.starts_at = m.starts_at "
                    "WHERE m.incident_id = ? AND a.status = 'firing'",
                    (iid,),
                )
            ]

    # ------------------------------------------------------------------ maintenance

    def add_maintenance(
        self, devices: list[str], duration_s: int, reason: str, actor: str
    ) -> dict[str, Any]:
        now = self.jobs.clock.now()
        wid = uuid.uuid4().hex
        row = {
            "window_id": wid,
            "devices": sorted(set(devices)),
            "starts_at": iso(now),
            "ends_at": iso(now + timedelta(seconds=duration_s)),
            "reason": reason,
            "created_by": actor,
        }
        with self.jobs.tx() as c:
            c.execute(
                "INSERT INTO maintenance_windows (window_id, devices_json, starts_at, ends_at, "
                "reason, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    wid,
                    _j(row["devices"]),
                    row["starts_at"],
                    row["ends_at"],
                    reason,
                    actor,
                    iso(now),
                ),
            )
            self.jobs.audit(actor, "maintenance.add", wid, "ok", row, conn=c)
        return row

    def end_maintenance(self, window_id: str, actor: str) -> None:
        with self.jobs.tx() as c:
            cur = c.execute(
                "UPDATE maintenance_windows SET ended_at = ? WHERE window_id = ? "
                "AND ended_at IS NULL",
                (self.now(), window_id),
            )
            if cur.rowcount != 1:
                raise NotFoundError(f"no open maintenance window {window_id}")
            self.jobs.audit(actor, "maintenance.end", window_id, "ok", conn=c)

    def maintenance(self, active_only: bool = False) -> list[dict[str, Any]]:
        now = self.now()
        with self.jobs.read() as c:
            rows = c.execute("SELECT * FROM maintenance_windows ORDER BY starts_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["devices"] = json.loads(d.pop("devices_json"))
            d["active"] = d["ended_at"] is None and d["starts_at"] <= now < d["ends_at"]
            if d["active"] or not active_only:
                out.append(d)
        return out

    def maintenance_for(self, devices: list[str] | set[str]) -> list[dict[str, Any]]:
        want = set(devices)
        return [w for w in self.maintenance(active_only=True) if want & set(w["devices"])]

    # ------------------------------------------------------------------ metrics

    def metrics_snapshot(self) -> dict[str, Any]:
        with self.jobs.read() as c:
            by_state = {
                r["state"]: int(r["n"])
                for r in c.execute(
                    "SELECT state, COUNT(*) AS n FROM incidents WHERE state != 'CLOSED' "
                    "GROUP BY state"
                )
            }
            counters = {r["name"]: int(r["value"]) for r in c.execute("SELECT * FROM counters")}
            oldest = c.execute(
                "SELECT MIN(created_at) FROM incidents WHERE state != 'CLOSED'"
            ).fetchone()[0]
            attempts: dict[tuple[str, str], int] = {}
            for r in c.execute(
                "SELECT j.state, p.body_json FROM jobs j JOIN plans p ON p.plan_id = j.plan_id "
                "WHERE j.kind = 'remediation' AND j.execute_requested_at IS NOT NULL"
            ):
                body = json.loads(r["body_json"])
                action = str((body.get("remediation") or {}).get("action", "unknown"))
                key = (action, str(r["state"]).lower())
                attempts[key] = attempts.get(key, 0) + 1
        return {
            "incidents_by_state": by_state,
            "counters": counters,
            "attempts": attempts,
            "oldest_open_created": parse_iso(oldest).timestamp() if oldest else 0.0,
        }


def incident_timings(d: dict[str, Any]) -> dict[str, Any]:
    """Seconds from the first alert's startsAt (Prometheus firing time) to incident
    creation / resolution / closure, from persisted UTC timestamps."""

    def ts(text: str | None) -> float | None:
        if not text:
            return None
        try:
            return parse_iso(text).timestamp()  # ms (store) and us (alert) forms both parse
        except ValueError:
            return None

    first = ts(d.get("first_alert_starts_at"))
    created = ts(d.get("created_at"))
    out: dict[str, Any] = {}
    if first is not None and created is not None:
        out["alert_firing_to_incident_s"] = round(created - first, 3)
    for key in ("resolved_at", "closed_at"):
        t = ts(d.get(key))
        if t is not None and created is not None:
            out[f"incident_to_{key.removesuffix('_at')}_s"] = round(t - created, 3)
    return out


def is_active(state: str) -> bool:
    return IncidentState(state) in ACTIVE
