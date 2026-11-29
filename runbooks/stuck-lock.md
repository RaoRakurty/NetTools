# Runbook: stuck lock

A job cannot acquire a per-device lock, or a device stays locked after the job that took it is gone.

## Symptoms

- A job ends `ACQUIRING_LOCKS -> FAILED` with one of (`jobs/store.py: acquire_locks`):
  - `lock unavailable: <device> locked by job <id> until <UTC time>` (normal lock, still within TTL)
  - `lock unavailable: <device> is held for RECOVERY by job <id>; resolve it first (netops recovery resolve)`
- `netops plan` shows `FAILED PRECHECKS: ['<device>:not-held-for-recovery']`.
- `netops_active_locks > 0` while no job is running. `netops_lock_failures_total` increased.
- `NetOpsRecoveryRequired` (critical) when the holder is a `RECOVERY_REQUIRED` job; `NetOpsJobStuck` (warning) when the holder is a job whose worker died.
- Job failure is fail-closed: `(nothing written)`.

How locks behave: acquired all-or-nothing in sorted device order, one fencing token per device, TTL `lock_ttl_s` = 120 s, renewed every 5 s by the worker heartbeat. A normal lock whose holder died simply expires. A **recovery hold never expires**.

## Safe diagnostics

```bash
netops jobs show <failed_job_id>            # the FAILED transition names the holder job id
netops jobs show <holder_job_id> --steps    # holder's state, write_phase, last_safe_step
netops jobs list
scripts/netops-ctl.sh status worker
curl -s 172.31.250.1:8000/metrics | grep -E '^netops_(active_locks|lock_failures_total|jobs_recovery_required|jobs_stuck)'
```

List the lock rows (read-only; the same data is `GET /api/v1/locks`, viewer role):

```bash
netops locks list            # DEVICE STATUS TOKEN HOLDER-JOB HOLDER-STATE EXPIRES
netops locks list --json
```

`status` is `held` (live, within TTL), `expired` (leftover row; blocks nobody, `acquire_locks` ignores it) or `recovery-hold` (never expires; `netops recovery resolve`). Never open the DB read-write.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Holder job is in an executing state and progressing | Legitimate contention: writes are serialized | Wait for it: `netops jobs wait <holder_job_id>`; then re-plan (your plan is probably stale now) |
| Holder is `RECOVERY_REQUIRED`, status `recovery-hold` | Intentional hold until an operator decides | [rollback-failure](rollback-failure.md), ending with `netops recovery resolve` |
| Holder is in an executing state but the worker is down | Orphan; lock expires in at most 120 s, job will be classified on restart | [worker-crash](worker-crash.md) |
| Holder is terminal, status `expired` | Expired leftover row; it does not block anyone (`acquire_locks` ignores expired rows) | No action; retry with a fresh plan |
| Holder is terminal, status `held` | Lock released late or lease lost at the very end | Wait out the TTL (2 minutes), then retry |
| Holder is a remediation job on the same device | Incident remediation in flight | Let it finish; see `netops incidents list --state active` |
| `netops_active_locks > 0` for more than 5 minutes with no executing or recovery job | Inconsistent state | Stop; escalate |

## Recovery

1. **Normal lock**: do nothing but wait. The lock is released when the holder finishes, or expires 120 s after the last heartbeat. Then create a fresh plan (a job that failed on locks is terminal `FAILED`; its approval was consumed):

   ```bash
   netops plan --env full --target <devices>
   netops approve <plan_id> --digest <digest> --reason "retry after lock contention"
   netops execute <plan_id> --wait
   ```

2. **Recovery hold**: follow [rollback-failure](rollback-failure.md) to determine device state, then

   ```bash
   netops recovery resolve <holder_job_id> --note "<what was verified or done>"
   ```

   It first validates the held devices read-only (services, running == intended, BGP) and releases the hold only if every check passes: `recovery resolved (validated) for job <id>; released [<devices>]`. Otherwise it refuses with exit 4 and keeps the hold; `--force --reason "..."` releases it anyway, audit-flagged `FORCED_RECOVERY_RESOLUTION`. It only works once, on a job in `RECOVERY_REQUIRED`; the job stays in that state with a resolution record.

3. **Orphaned holder**: `make worker-up`; the worker takes the job over, classifies it, and either releases the locks or converts them into a recovery hold.

There is no "force unlock". Do not delete rows from `device_locks`, do not edit `expires_at`, and do not bump the fencing counter. Fencing only protects devices if the lock table is never edited by hand.

Reference: `artifacts/evidence/milestones/slice-g/20261129T080816Z-762878adba864ebf9992571f6ad75696` (a change job against leaf1 while a remediation job held it with token 27: `ACQUIRING_LOCKS → FAILED lock unavailable`).

## Stop / escalation conditions

- A lock persists with no explainable holder.
- Two jobs both believe they hold the same device (a `LockLostError`/fencing failure in a job's result). The affected job stops by design; treat any write after that message as a defect.
- Someone asks to clear a recovery hold without having looked at the device.
- The DB cannot be read ([db-unavailable](db-unavailable.md)).

## Evidence

- `netops jobs show` for both the blocked job and the holder (transition reasons carry the fencing tokens: `locks held, fencing tokens {...}`).
- `netops locks list --json` output and the metrics lines above.
- For a resolved hold: the `recovery-validate` bundle, the note (and forced reason) text, and the follow-up plan/job bundles; `netops evidence verify <bundle>`.
