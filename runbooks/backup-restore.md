# Runbook: backup and restore

How pre-change device backups work, how to use them, and how a device or the lab is brought back to a known state.

Facts (`src/netops360/deployment/backup.py`, ADR-0008):

- The worker takes a backup of every device **before its first write** in a job. No backup, no write (fail closed).
- Location: `backups/<plan_id>/<device>/` (git-ignored, directories 0700, files 0600): `version.json`, `config_db.running.json`, `config_db.startup.json`, `frr.running.conf`, `frr.saved.conf`, `bgp_state.json`, `meta.json` (time, plan and job ids, intent/config digests, SHA-256 of every file). Config text is redacted like evidence.
- Retention: the newest `backup_retention` (20) plan directories are kept; older ones are pruned after jobs.
- The backup's consumer is the job's own rollback: GCU `config rollback <checkpoint>` verified against `config_db.running.json`, then a compensating FRR delta back to `frr.running.conf`, then full validation.
- **There is no `netops` command that restores a backup directory to a device**, and no backup of the SQLite state DB. The source of truth is `intent/` in Git; restore means "converge the device to intent (current or reverted)".
- "Saved config" on sonic-vs is `/etc/sonic/config_db.json` and `/etc/frr/frr.conf` inside the container FS. It does not survive a node redeploy.

## Symptoms

- A job fails before writing with `BackupError: <device>: backup read failed: ...` (device reads failing).
- Rollback reports `backup ... unreadable` or `backup file ... digest mismatch` → `RECOVERY_REQUIRED` (`NetOpsRecoveryRequired`).
- A device is known to be wrong and someone asks to "restore last night's config".
- A node was redeployed and came up with image defaults.
- `NetOpsConfigDrift` (warning, 2 m) persists after a change: running differs from the generated candidate.

## Safe diagnostics

```bash
ls -lt backups/ | head                                  # newest plan directories
ls -l backups/<plan_id>/<device>/
python3 -m json.tool backups/<plan_id>/<device>/meta.json | head -40      # ids, time, per-file sha256
( cd backups/<plan_id>/<device> && sha256sum config_db.running.json frr.running.conf )   # compare with meta.json "files"
netops plans show <plan_id> ; netops jobs show <job_id> --steps

# Current device state to compare against the backup or intent
dx leaf1 sonic-cfggen -d --print-data                   # running CONFIG_DB
dx leaf1 cat /etc/sonic/config_db.json                  # saved CONFIG_DB
dx leaf1 vtysh -c 'show running-config'
dx leaf1 sha256sum /etc/sonic/config_db.json /etc/frr/frr.conf
dx leaf1 config list-checkpoints                        # GCU checkpoints still on the device

netops plan --env full --target leaf1                   # read-only: the exact delta from live state to intent
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_config_drift'
```

Backups can embed configuration: do not paste them into tickets or evidence.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Device differs from intent, intent is right | Drift or failed change | Recovery A |
| Device matches intent, intent is wrong (bad change merged) | Roll back the intent, not the device | Recovery B |
| Job in `RECOVERY_REQUIRED` | Rollback could not be proven | [rollback-failure](rollback-failure.md) first |
| Node redeployed or dead | Config gone with the container | Recovery C |
| Running differs from saved (`unsaved` in the plan diff) | Persistence step did not complete | Recovery A; the plan includes the persist operation |
| Backup digest mismatch | Backup damaged or edited | Do not use it; rely on intent; escalate if it was needed for a rollback |
| Need the config "as it was at time T" | Historical state | Read the backup or the job's evidence bundle for comparison only; restore via the Git revision of intent from that time (Recovery B) |
| `BackupError` before any write | Device unreadable | Fix device health; nothing to restore |

## Recovery

A. **Converge to current intent** (the normal restore):

```bash
netops plan --env full --target leaf1
netops diff --plan <plan_id>
netops approve <plan_id> --digest <digest> --reason "restore leaf1 to intent"
netops execute <plan_id> --wait
```

The job takes a fresh backup, checkpoints, applies, verifies postconditions, persists (`config save -y`, `vtysh write memory`) and validates.

B. **Restore a previous intent**: revert the offending commit in Git (a new commit, never `reset --hard` or force-push), then `netops intent validate --env full`, `netops generate --env full`, review the generated diff, and run Recovery A. The plan binds to the new git SHA and digests.

C. **Rebuild a node or the lab**: `netops lab down --env full`, `netops lab up --env full`, `netops lab bootstrap --env full`. Bootstrap normalizes `switch_type`, applies CONFIG_DB via GCU and FRR via vtysh, saves, and verifies; a second run is a no-op.

D. **Verification after any restore**: `netops validate --suite full --env full`; `netops_config_drift` is 0 for every device and scope (`config_db`, `frr`); saved equals running.

Not supported, do not improvise: copying `config_db.running.json` into the container and running `config reload` or `config load`; replacing `/etc/frr/frr.conf` and restarting FRR; `docker restart`; writing Redis. Hand-running `config rollback <checkpoint>` outside a job bypasses locks, fencing, FRR compensation and validation.

Backup housekeeping: pruning is automatic. Deleting backup directories by hand is mass deletion under the project rules; ask the owner.

## Stop / escalation conditions

- The plan diff during a restore contains changes nobody can explain.
- A restore is requested for both spines, or both uplinks of a leaf, in one step.
- The only good copy of a needed state is a backup that fails its digests.
- State DB loss ([db-unavailable](db-unavailable.md)): not covered by device backups.

## Evidence

- `meta.json` digests of the backup consulted (not the config bodies).
- The restore plan, `netops jobs show <job_id> --steps`, and the job bundle; the validation bundle from step D.
- For Recovery B: the reverting commit SHA.
- `netops evidence verify <bundle>`.
