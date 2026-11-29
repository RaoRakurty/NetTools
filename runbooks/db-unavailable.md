# Runbook: DB unavailable

The SQLite state store (`tmp/state/netops360.db`, WAL mode; path from `config/profiles/<profile>.yml` `db_path` or `NETOPS360_DB`) cannot be read or written. It holds plans, approvals, jobs, transitions, device locks, the fencing counter, incidents, maintenance windows and the audit log (ADR-0011).

## Symptoms

- `curl -s 172.31.250.1:8000/ready` returns 503 with `"job_store": "error: ..."`.
- `netops_job_store_up 0` on the API's `/metrics` (job metrics disappear). **No alert rule watches this metric.**
- `NetOpsMonitoringTargetDown{job="netops-api"}` (warning, 2 m) if the API itself has died.
- CLI commands fail with SQLite errors such as `database is locked` (after the 15 s busy timeout), `unable to open database file`, `disk I/O error`, `database disk image is malformed`.
- Worker log: `LEASE LOST: ...` (heartbeat could not write), then the job stops without further writes. `NetOpsJobStuck` may follow.
- Alertmanager webhook deliveries fail; Alertmanager retries them (exact status code `UNVERIFIED`).

Fail-closed behaviour to rely on: a worker that cannot heartbeat loses its lease and stops before its next write; nothing can be approved or queued; device locks cannot be acquired.

Alerts added in the hardening pass: `NetOpsJobStoreDown` (`netops_job_store_up == 0`), possibly `NetOpsMonitoringTargetDown` for the API.

## Safe diagnostics

```bash
curl -s 172.31.250.1:8000/health ; curl -s 172.31.250.1:8000/ready
curl -s 172.31.250.1:8000/metrics | grep -E '^netops_(job_store_up|jobs_stuck|active_locks)'
scripts/netops-ctl.sh status api ; scripts/netops-ctl.sh status worker
tail -n 50 tmp/run/api.log ; tail -n 50 tmp/run/worker.log
ls -l tmp/state/                       # netops360.db, -wal, -shm present? owner and mode?
df -h tmp/state                        # disk full?
echo "${NETOPS360_DB:-unset} ${NETOPS360_PROFILE:-unset}"   # pointing at a different file than the API/worker?
netops jobs list                       # does a plain read work?
```

Read-only integrity checks (never open the file read-write by hand):

```bash
sqlite3 'file:tmp/state/netops360.db?mode=ro' 'PRAGMA integrity_check;'
sqlite3 'file:tmp/state/netops360.db?mode=ro' 'PRAGMA journal_mode;'     # expect wal
sqlite3 'file:tmp/state/netops360.db?mode=ro' 'SELECT state, COUNT(*) FROM jobs GROUP BY state;'
```

Running these against a live WAL database from the `sqlite3` CLI is `UNVERIFIED` on this host (the binary is installed; the platform itself only uses Python's `sqlite3`).

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Reads work from the CLI, API says error | API process problem or it uses another path/profile | Compare env; `scripts/netops-ctl.sh restart api` |
| `database is locked` persistently | A process holds a write transaction (hung worker, a stray `sqlite3` session, a copy in progress) | Find and end the holder cleanly (`make worker-down`); never delete `-wal`/`-shm` |
| `unable to open database file` | Wrong working directory, missing `tmp/state`, or permissions | Run from the repo root; check ownership (`rao`) |
| Disk full | Writes impossible | Free space (not evidence or backups without the owner's say); then restart API and worker |
| `integrity_check` not `ok`, or "malformed" | Corruption | Stop everything; Recovery C; escalate |
| DB file missing | Deleted or path changed | Recovery C; do **not** let a process create a fresh empty DB silently |
| Everything healthy, a job was in flight during the outage | Lease expired | [worker-crash](worker-crash.md) for classification |

## Recovery

A. **Transient lock or process fault**

```bash
make worker-down                       # finishes the current job first; do not kill -9
scripts/netops-ctl.sh restart api      # use LISTEN=172.31.250.1:8000 if Prometheus/Alertmanager must reach it
curl -s 172.31.250.1:8000/ready
make worker-up                         # recovers orphans first
```

B. **Disk or permission problem**: fix the cause, then A. Job history is append-only and survives restarts (`milestones/slice-g/20261129T082608Z-38226d99d66c`: API restarted with an incident OPEN; state, alerts, events and transitions identical afterwards).

C. **Corrupt or lost database**. There is no backup, export or repair command for the state DB in this repository, and no scheduled copy. Options, all needing the lab owner:

1. Stop API and worker (`make api-down`, `make worker-down`). Preserve the damaged files (`netops360.db`, `-wal`, `-shm`) by copying them aside; do not delete them.
2. Restore a file-level copy if the owner has one (`UNVERIFIED`: no procedure exists; a copy must have been taken with API and worker stopped to be consistent).
3. Otherwise start with a new database. Consequences: all plans, approvals, job history, incidents, maintenance windows and audit events are gone from the store (evidence bundles under `artifacts/evidence/` and backups under `backups/` remain); **recovery holds and fencing history are lost**, so before any new change verify every switch by hand: `netops validate --suite full --env full`, and plan with `--target all` to see the full delta. API tokens are unaffected (`secrets/api_tokens.json`).

After any recovery: `netops jobs list`, `netops incidents list`, `/ready` returns 200, `netops_job_store_up 1`.

## Stop / escalation conditions

- Corruption or loss (Recovery C) in any form.
- A job was `RUNNING`, `ROLLING_BACK` or `RECOVERY_REQUIRED` when the DB failed: device state is uncertain and the lock that protected it may be gone.
- Evidence that the DB was edited outside the application (triggers keep `job_transitions` and `audit_events` append-only and approvals immutable apart from consumption; a trigger error in a log is a tamper signal).
- Anyone proposes editing rows by hand to "unstick" a job or lock.

## Evidence

- `/ready` body, the metrics lines, `ls -l tmp/state/`, `df -h` output, API and worker log excerpts.
- `PRAGMA integrity_check` result.
- A preserved copy of the damaged DB files (they contain plans and audit data, not secrets, but keep them out of Git; `tmp/` is ignored).
- Post-recovery `netops validate --suite full --env full` bundle and `netops evidence verify <bundle>`.
