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
netops locks list                              # device, status (recovery-hold), holder job, fencing token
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

`netops recovery resolve <job_id> --note "..."` (`deployment/recovery.py`) first runs a **read-only validation of the job's devices** (recovery holds + plan targets + `touched_devices`): `services-running`, `running-vs-intended` (managed CONFIG_DB scope and owned FRR constructs equal the generated candidate) and `bgp-established`. It writes a `recovery-validate` evidence bundle and:

- every check passes: releases the hold, mode `validated`;
- any check fails, or the validation cannot run (lab down, node dead): **refuses, exit 4, locks retained**, audit event `recovery.resolve` outcome `refused`;
- `--force --reason "..."`: releases the hold anyway, mode `forced`, audit flag `FORCED_RECOVERY_RESOLUTION` with the failed checks and your reason. `--force` without `--reason` is exit 2.

Either way the job stays `RECOVERY_REQUIRED` (terminal, ADR-0011) and gains a resolution record (`recovery_resolved_at`, `recovery_resolved_by`, `recovery_resolution`: mode, note, reason, checks, evidence), shown by `netops jobs show <job_id>` and `GET /api/v1/jobs/<id>`. `netops_jobs_recovery_required` counts only unresolved jobs, so `NetOpsRecoveryRequired` clears at the next scrape. A second resolve, or a job in any other state, is refused (exit 2).

**A. State equals intent and validation passes** (typically the change landed and only the postcondition proof failed)

```bash
netops recovery resolve <job_id> --note "verified leaf1 equals intent; validation 50/50 bundle <id>"
netops plan --env full --target <devices>      # expect: changed none
```

If every device equals the **backup** (old state) instead, `running-vs-intended` fails by design (intent still holds the new change). Either revert the intent change in Git and `netops generate --env full` first (then validation passes and A applies), or force with the reason and converge by plan as in B.

**B. Mixed state, or consistent old state you want to converge forward**

1. Validation will fail, so the hold can only be released explicitly (the hold blocks the only tool that can fix the device):
   `netops recovery resolve <job_id> --note "leaf1 mixed: CONFIG_DB at backup, FRR partially new" --force --reason "converge by reviewed plan"`
2. Immediately plan only the affected device and review the diff line by line; it is computed from live state, so it contains exactly what is needed to reach intent:

   ```bash
   netops plan --env full --target leaf1
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "recover job <job_id>"
   netops execute <plan_id> --wait
   ```

3. If the intent change itself was the problem, revert it in Git first, `netops generate --env full`, then plan. Converging to the reverted intent is the supported way back.

**C. Node dead**: the validation cannot run, so force: `netops recovery resolve <job_id> --note "leaf1 dead" --force --reason "node dead; redeploying"`. Then recreate just that switch, which also bootstraps it to intent and validates: `netops lab redeploy-node --env full --node leaf1 --i-understand-this-is-disruptive` (it refuses while a lock or recovery hold is on the device, hence resolve first). Several dead nodes: full redeploy ([lab-startup-failure](lab-startup-failure.md) recovery A).

Never: `config reload`, `docker restart`, Redis writes, hand-applied `config rollback`/`vtysh` edits, re-running the failed job, or editing `device_locks`. There is no CLI that restores a backup directory directly; see [backup-restore](backup-restore.md). Ansible's `recovery` action (`resolve=true`) runs the same validation and never forces.

Reference drill: `artifacts/evidence/milestones/slice-d/20261129T064954Z-bbd279a02ff8456797a14ea1280150eb` (injected postcheck failure plus rollback failure: `ROLLING_BACK → RECOVERY_REQUIRED`, exit 5, locks held).

## Stop / escalation conditions

- You cannot classify a device as old, new or mixed from read-only state.
- The recovery plan's diff contains operations you cannot explain.
- The recovery job itself ends `RECOVERY_REQUIRED`.
- Both members of a redundant pair (both spines, or both uplinks of one leaf) are in doubt.
- The backup fails its digest check (`meta.json` hashes).
- You are about to `--force` a resolution without having classified every device as old, new or mixed.

## Evidence

- The failed job's bundle and `netops jobs show <job_id> --steps` output, captured **before** resolving.
- Read-only device state used for the old/new/mixed decision.
- The `recovery-validate` bundle printed by `netops recovery resolve`, the exact `--note` (and `--reason` if forced) text; `netops jobs show <job_id>` after resolving (resolution record); the recovery plan, its job bundle, and a final `netops validate --suite full --env full` bundle.
- `netops evidence verify <bundle>` for each.
