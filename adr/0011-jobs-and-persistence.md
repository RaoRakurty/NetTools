# ADR-0011: Job execution architecture and persistence store

- **Status:** Accepted (Slice D, 2026-11-29: SQLite WAL store with append-only triggers, leases, fencing; SIGKILL-mid-write test → RECOVERY_REQUIRED; live drills in `milestones/slice-d/`)
- **Date:** 2026-11-29

## Context
Network change jobs must survive API restarts and worker crashes. They must never be blindly retried after an uncertain write, and must be fenced so a stale worker can't keep writing. The spec forbids FastAPI `BackgroundTasks` for change jobs and suggests SQLite WAL for the MVP.

## Options
1. **SQLite (WAL) + one dedicated worker process.** Zero-ops, ACID, a single file, enough for one engineer's lab.
2. Postgres + a queue library. More moving parts; listed as stretch in the spec.
3. Celery/Redis or Temporal. A distributed workflow engine, which is an explicit non-goal.

## Decision
Option 1.

**Tables**
- `jobs`: id, kind, state, plan_id, idempotency_key **UNIQUE**, created_by, timestamps (UTC), lease_owner, lease_expires_at, heartbeat_at, cancel_requested, last_safe_step, result_json.
- `job_transitions`: append-only (id, job_id, from, to, at, actor, reason). Rows are only ever INSERTed. A trigger rejects UPDATE/DELETE.
- `device_locks`: device PK, holder_job_id, fencing_token, expires_at.
- `fencing_counter`: a single monotonic sequence.
- `plans`, `approvals` (ADR-0012), `audit_events` (append-only, trigger-protected).

**Rules**
- **State machine** exactly as in the spec. Transitions are validated in code against an explicit allowed-edge table, and every edge is unit-tested, including the forbidden ones.
- **Worker lease:** the worker claims a job with `UPDATE … WHERE lease_expires_at < now` inside `BEGIN IMMEDIATE`, then heartbeats every N s. A lost lease aborts before the next operation.
- **Device locks** are acquired in sorted device order (avoids deadlock). Each acquisition increments the fencing counter. **Every write step re-reads the lock row and checks that token == held token** before invoking the transport. A mismatch raises `LockLost`, which leads to RECOVERY_REQUIRED if a write may have partially happened, else FAILED.
- **Restart recovery:** jobs found in a non-terminal state with an expired lease are classified from `last_safe_step`:
  - Before any write → STALE: the operator re-plans; nothing is retried automatically.
  - After a write started but before its postcondition was verified → **RECOVERY_REQUIRED**.
  - After a verified write → resume validation only.
- **Cancellation is cooperative:** checked between steps, never mid-write.
- **Clock:** the clock is injected, persisted times are UTC, and durations use a monotonic clock.

## Consequences
One worker means writes are serialized lab-wide. That's acceptable and simpler to reason about, because the device locks still matter (CLI and API paths share the same DB). SQLite's file location goes in config and is git-ignored.

## Verification evidence (to collect)
Unit tests: the transition table, fencing (stale token rejected), idempotency (duplicate key returns the same job), restart classification. Failure tests: worker killed mid-job, lock expiry. Live: one plan executed through the worker against the lab.

## Addendum (hardening pass): recovery resolution
A RECOVERY_REQUIRED job stays terminal. `netops recovery resolve` first runs read-only validation of the job's devices (services, running-vs-intended, BGP). Only if every check passes does it release the locks and record `recovery_resolved_by`/`recovery_resolution`. Otherwise `--force --reason` is required and audit-flagged `FORCED_RECOVERY_RESOLUTION`. `netops_jobs_recovery_required` counts only unresolved jobs.

## Revisit triggers
More than one worker host; multi-user concurrency; Postgres stretch.
