# Runbook: worker crash

The change worker (`netops worker run`, the only process that writes to devices) died, was killed, or lost its lease while idle or mid-job.

## Symptoms

- `scripts/netops-ctl.sh status worker` prints `worker not running` (exit 1).
- `curl -s 172.31.250.1:8000/ready` shows `"worker_heartbeat_age_s": null` (no running worker registered) or a growing age.
- `netops_worker_heartbeat_timestamp_seconds` is 0 or old. **No alert rule covers this metric**; a dead idle worker is silent.
- `NetOpsJobStuck` (warning, `netops_jobs_stuck > 0` for 5 m): a job in an executing state whose lease expired, or with no progress for `job_stuck_after_s` (900 s).
- `NetOpsRecoveryRequired` (critical) after the worker restarts and classifies a job that died mid-write.
- Queued jobs stay `APPROVED`; `netops execute --wait` hangs until its timeout. Incidents stop being auto-diagnosed (the worker runs the incident pass).

Alerts added in the hardening pass: `NetOpsWorkerDown` (warning: heartbeat older than 3× interval while work is queued or the last worker died uncleanly; an intentionally stopped idle worker does not fire), `NetOpsJobsStuck`.

## Safe diagnostics

```bash
scripts/netops-ctl.sh status worker
tail -n 100 tmp/run/worker.log               # last job, traceback, 'signal 15: stopping after the current job'
curl -s 172.31.250.1:8000/ready
curl -s 172.31.250.1:8000/metrics | grep -E '^netops_(jobs_total|jobs_stuck|jobs_recovery_required|active_locks|worker_heartbeat)'
netops jobs list                             # look for ACQUIRING_LOCKS, PRECHECKING, RUNNING, VALIDATING, ROLLBACK_REQUIRED, ROLLING_BACK
netops jobs show <job_id> --steps            # write_phase and last_safe_step decide the restart verdict
```

Predict what a restart will do before you start it (`jobs/worker.py: classify_orphan`):

| Persisted state of the orphaned job | Restart verdict | Result |
|---|---|---|
| `ROLLBACK_REQUIRED` or `ROLLING_BACK` | recovery-required | `RECOVERY_REQUIRED`, locks held on the plan's targets |
| `write_phase=in-flight` | recovery-required | `RECOVERY_REQUIRED`, locks held |
| `write_phase=verified` | resume-validation | Full suite runs; `SUCCEEDED` if all devices were done, `FAILED ... re-plan` if only some were, `RECOVERY_REQUIRED` if validation fails |
| No write started | stale | `STALE` (or `FAILED` if it was `VALIDATING`); locks released; nothing retried |

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Worker down, no executing jobs | Idle crash or clean stop | Recovery step 1 only |
| Worker down, a job in an executing state | Orphan; the lease (30 s) has expired or will | Capture `jobs show --steps`, then start the worker and let it classify |
| Worker running, job not progressing, `NetOpsJobStuck` | Hung device command or lost lease | Read the log; `netops jobs cancel <job_id>` (cooperative); if still stuck, stop/start the worker |
| Log shows `LEASE LOST ... stopping without further writes` | Heartbeat could not renew (DB locked, host stall) | Check [db-unavailable](db-unavailable.md) and host load, then restart the worker |
| Repeated crashes on the same job | Defect or device fault | Stop; do not loop restarts |
| Worker was started with `NETOPS360_ALLOW_FAULTS=1` | Drill configuration left behind | Restart it without the variable |

## Recovery

1. Start the worker (it runs `recover_orphans()` first, before claiming anything new):

   ```bash
   make worker-up                      # = PROFILE=lab scripts/netops-ctl.sh start worker
   tail -n 50 tmp/run/worker.log       # '[restart] job <id> in <state> (...) -> <verdict>'
   ```

2. Follow the verdict for each orphan:
   - `STALE`: re-plan and re-approve ([stale-plan](stale-plan.md)). Nothing was written.
   - `FAILED: interrupted after verified writes on [...]; not applied: [...]`: the applied devices validated; `netops plan` again, the new plan holds only the remaining delta.
   - `SUCCEEDED`: verify with `netops validate --suite full --env full`.
   - `RECOVERY_REQUIRED`: [rollback-failure](rollback-failure.md).
3. Confirm the API sees the worker: `/ready` reports a small `worker_heartbeat_age_s`; `netops_jobs_stuck` returns to 0.
4. To stop a worker deliberately use `make worker-down`: it sends SIGTERM and the worker finishes its current job first (the script waits up to 10 minutes). Never `kill -9` a worker: a kill during a write is exactly what produces `RECOVERY_REQUIRED` (`tests/unit/test_worker.py::test_worker_killed_mid_write_becomes_recovery_required`).

There is one worker by design (ADR-0011). Do not start a second one to "help": the script refuses when its pidfile is live, and a hand-started second worker would only be safe because of fencing, not because it is supported.

## Stop / escalation conditions

- An orphan is classified `RECOVERY_REQUIRED`.
- The worker exits again right after start, or the same job stalls it twice.
- `tmp/run/worker.pid` exists but the process is not `netops worker run` (stale pidfile reuse): investigate before starting.
- The database is unreadable ([db-unavailable](db-unavailable.md)).

## Evidence

- `tmp/run/worker.log` around the crash and around the restart classification.
- `netops jobs show <job_id> --steps` before and after restart; the bundle a resumed job writes.
- The audit event `job.restart-classification` is stored in the DB (no CLI lists audit events; see [db-unavailable](db-unavailable.md) for read-only access).
- `netops evidence verify <bundle>`.
