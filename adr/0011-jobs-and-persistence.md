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

## Addendum (security review F1/F5/F13/F17, 2026-11-29): exception and lease semantics
- **Unexpected exceptions.** The executor classifies every exception, not only `NetOps360Error`: if a write had begun (`touched` non-empty) the job ends **RECOVERY_REQUIRED** with its locks held as recovery holds (exit 5, never retried); before any write it ends **FAILED** and its locks are released. Locks are never released while the job is in a non-terminal state: if even the classification transition fails, the locks stay and the lease is cleared so restart classification (`write_phase`) decides.
- **Worker survival.** Whatever still escapes the executor is caught by the worker: a job still APPROVED (for example a plan failing digest verification when the executor is built) goes STALE instead of being re-claimed forever; an executing job has its lease cleared for restart classification. The run loop continues after any error. Validation runs abandoned by a crashed worker end `error` and are not re-queued.
- **Heartbeat.** A definitive refusal (another worker owns the lease) aborts at once; a transient DB error (e.g. SQLITE_BUSY) is retried until `worker_lease_s - worker_heartbeat_s` has passed since the last success.
- **Lease guards.** `set_write_phase`, `add_step` and `finish` take `lease_owner` and refuse (LeaseLostError) unless that worker holds the lease, so a worker that lost its job cannot move the restart point.
- **Evidence binding.** `finish` records the bundle's manifest SHA-256 on the job row (`evidence_manifest_sha256`, additive column migration).

Tests: `test_executor.py::test_unexpected_exception_after_write_is_recovery_required_and_keeps_locks`, `::test_unexpected_exception_before_write_fails_and_releases_locks`; `test_worker.py::test_worker_survives_unexpected_exception_and_processes_next_job`, `::test_unstartable_job_goes_stale_instead_of_crash_looping`, `::test_escaped_exception_keeps_locks_and_hands_job_to_restart_classification`, `::test_heartbeat_*`, `::test_abandoned_validation_run_is_reaped_not_requeued`; `test_security_hardening.py::test_write_phase_steps_and_finish_are_lease_guarded`.

## Revisit triggers
More than one worker host; multi-user concurrency; Postgres stretch.
