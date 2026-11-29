# Runbook: rollback failure (RECOVERY_REQUIRED)

A write's postcondition could not be proven, or the rollback failed or did not validate. The job is `RECOVERY_REQUIRED`, the device locks are held, and nothing will be retried automatically (ADR-0008, ADR-0011).

## Symptoms

- `NetOpsRecoveryRequired` (critical, `netops_jobs_recovery_required > 0`, fires immediately).
- `netops execute --wait` / `netops jobs wait` exits **5**.
- Transitions end `ROLLING_BACK -> RECOVERY_REQUIRED`, `RUNNING -> RECOVERY_REQUIRED` or `VALIDATING -> RECOVERY_REQUIRED`. Reasons include `rollback failed: ...`, `rollback validation failed`, `uncertain state after TransportError/LockLostError`, `unexpected ... after writes`, `worker restart: lease expired ... write_phase=in-flight`.
- Worker log: `RECOVERY_REQUIRED: device locks held; inspect evidence, recover, then 'netops recovery resolve <job_id>'`.
- New plans and jobs touching those devices fail: `<device> is held for RECOVERY by job <id>; resolve it first (netops recovery resolve)`.

## Safe diagnostics

```bash
netops jobs show <job_id> --steps      # recovery_reason, touched_devices, write_phase, last_safe_step, state_digests
netops plans show <plan_id> ; netops diff --plan <plan_id>
netops lab health --env full
netops validate --suite full --env full        # what is actually broken right now
curl -s 172.31.250.1:8000/metrics | grep -E '^netops_(jobs_recovery_required|active_locks)'
```

For each device in `touched_devices`, compare running state with the backup in `backups/<plan_id>/<device>/` (`config_db.running.json`, `frr.running.conf`, `bgp_state.json`, `meta.json`):

```bash
dx leaf1 sonic-cfggen -d --print-data          # running CONFIG_DB
dx leaf1 vtysh -c 'show running-config'        # running FRR
dx leaf1 config list-checkpoints               # is the plan checkpoint still there?
dx leaf1 vtysh -c 'show bgp ipv4 unicast summary json'
dx leaf1 supervisorctl status
dx leaf1 sha256sum /etc/sonic/config_db.json /etc/frr/frr.conf
```

`netops plan --env full --target leaf1` is read-only and still works while the hold is in place: its diff is the exact delta from live state to intent, and it lists `FAILED PRECHECKS: ['leaf1:not-held-for-recovery']` so that plan cannot be used for the fix. Use it to see what differs.

Decide which of three states each device is in: equals the backup (old), equals intent (new), or mixed.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Every touched device equals the backup, validation passes | Rollback landed; only the proof failed | Recovery A |
| Every touched device equals intent, validation passes | The change landed; the postcondition check failed late | Recovery A (the next plan will be empty or small) |
| Mixed state on a device (for example CONFIG_DB rolled back, FRR not) | Partial rollback; FRR rollback is compensating, not transactional | Recovery B |
| Device unreachable or services down | Node failure during the change | Recovery C |
| Fabric validation fails on devices not in `touched_devices` | Wider fault | Stop; escalate |
| More than one job in `RECOVERY_REQUIRED` | Systemic | Stop all changes; escalate |

## Recovery

The supported principle: get devices to a known state through platform paths, then release the hold, then let a fresh plan converge to intent.

**A. State is consistent (old or new) and validation passes**

```bash
netops recovery resolve <job_id> --note "verified leaf1 equals pre-change backup; validation 50/50 bundle <id>"
netops plan --env full --target <devices>      # shows any remaining delta
```

**B. Mixed state**

1. Release the hold with an honest note (the hold blocks the only tool that can fix the device):
   `netops recovery resolve <job_id> --note "leaf1 mixed: CONFIG_DB at backup, FRR partially new; converging by plan"`
2. Immediately plan only the affected device and review the diff line by line; it is computed from live state, so it contains exactly what is needed to reach intent:

   ```bash
   netops plan --env full --target leaf1
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "recover job <job_id>"
   netops execute <plan_id> --wait
   ```

3. If the intent change itself was the problem, revert it in Git first, `netops generate --env full`, then plan. Converging to the reverted intent is the supported way back.

**C. Node dead**: `netops recovery resolve <job_id> --note "leaf1 dead; redeploying lab"`, then redeploy and bootstrap ([lab-startup-failure](lab-startup-failure.md) recovery A). Bootstrap re-applies intent idempotently.

What `netops recovery resolve` does (`jobs/store.py: resolve_recovery`): deletes the job's `recovery_hold` lock rows, stamps `recovery_resolved_at`, writes an audit event `recovery.resolve` with your actor and note, and clears `netops_jobs_recovery_required`. It performs **no device action and no verification**, and the job remains `RECOVERY_REQUIRED` (terminal). It refuses any job not in that state (exit 2). `--note` is mandatory.

Never: `config reload`, `docker restart`, Redis writes, hand-applied `config rollback`/`vtysh` edits, or re-running the failed job. There is no CLI that restores a backup directory directly; see [backup-restore](backup-restore.md).

Reference drill: `artifacts/evidence/milestones/slice-d/20261129T064954Z-bbd279a02ff8456797a14ea1280150eb` (injected postcheck failure plus rollback failure: `ROLLING_BACK → RECOVERY_REQUIRED`, exit 5, locks held).

## Stop / escalation conditions

- You cannot classify a device as old, new or mixed from read-only state.
- The recovery plan's diff contains operations you cannot explain.
- The recovery job itself ends `RECOVERY_REQUIRED`.
- Both members of a redundant pair (both spines, or both uplinks of one leaf) are in doubt.
- The backup fails its digest check (`meta.json` hashes).

## Evidence

- The failed job's bundle and `netops jobs show <job_id> --steps` output, captured **before** resolving.
- Read-only device state used for the old/new/mixed decision.
- The exact `--note` text; the recovery plan, its job bundle, and a final `netops validate --suite full --env full` bundle.
- `netops evidence verify <bundle>` for each.
