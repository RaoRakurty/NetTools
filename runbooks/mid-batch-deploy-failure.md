# Runbook: mid-batch deploy failure

A change job failed after it started writing: on the canary, or in a later batch. The executor rolls back what it touched and validates the rollback.

## Symptoms

- `netops execute <plan_id> --wait` exits **1** and the job ends `ROLLED_BACK` (expected safe outcome), or `FAILED ... (nothing written)` / `FAILED ... (no device was written)`.
- Transitions in `netops jobs show`: `RUNNING -> ROLLBACK_REQUIRED -> ROLLING_BACK -> ROLLED_BACK`.
- Worker log: `post-validation FAILED`, `rollback validation: full non-disruptive suite (running == backup)`.
- Exit **5** / `RECOVERY_REQUIRED` means the rollback itself failed: go to [rollback-failure](rollback-failure.md).
- No alert fires for `ROLLED_BACK`. During the change window `NetOpsBgpNeighborDown` may fire briefly while sessions reset (one at a time, about 2.1 s each).
- A remediation job that fails moves its incident to ESCALATED.

## Safe diagnostics

```bash
netops jobs show <job_id> --steps      # which device/step failed; result.rollback_reason; touched_devices; devices_unchanged
netops plans show <plan_id>            # stages: canary | batches | spines (one per batch)
netops diff --plan <plan_id>
netops lab health --env full
netops validate --suite full --env full
tail -n 100 tmp/run/worker.log
```

Per touched device, confirm running state equals the pre-change backup (`backups/<plan_id>/<device>/`):

```bash
dx leaf1 vtysh -c 'show running-config'
dx leaf1 sonic-cfggen -d --print-data
dx leaf1 sha256sum /etc/sonic/config_db.json /etc/frr/frr.conf   # saved files; compare with evidence digests
dx leaf1 vtysh -c 'show bgp neighbors json'                      # negotiated timers back to the pre-change value
dx leaf1 config list-checkpoints                                 # the plan checkpoint is removed after a clean rollback
```

`result.state_digests` in the job shows, per device, the plan-time digest, the end digest and `changed: true|false`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| `ROLLED_BACK`, validation passes, untouched devices `changed: false` | Canary/batch failure contained | Analyse the failed postcheck; fix intent or environment; re-plan |
| Failure was on the canary | Remaining devices received 0 writes by design | Same as above; do not "continue from the next device" |
| `FAILED (nothing written)` with `lock unavailable` | Another job or a recovery hold owns a device | [stuck-lock](stuck-lock.md) |
| `FAILED` with `fault injection requested but this worker was not started with NETOPS360_ALLOW_FAULTS=1` | A drill was queued against a normal worker | Nothing to fix; do not restart the worker with faults enabled outside a drill |
| `FAILED: interrupted after verified writes on [...]; not applied: [...]; re-plan` | Worker restarted mid-rollout; applied devices validated, the rest untouched | Re-plan: the new plan contains only the remaining delta ([worker-crash](worker-crash.md)) |
| `ROLLED_BACK` with reason mentioning cancel | Cancel was requested after a write; the executor rolled back between operations | Verify like any `ROLLED_BACK` |
| `CANCELLED` | Cancel took effect before any device was written | Nothing to undo |
| `RECOVERY_REQUIRED` | Rollback or a postcondition could not be proven | [rollback-failure](rollback-failure.md) |
| Fabric unhealthy although job says `ROLLED_BACK` | Unrelated fault or validation gap | Stop; capture evidence; treat as an incident |

## Recovery

1. Do nothing to the devices by hand. `ROLLED_BACK` already means: GCU `config rollback <plan-id checkpoint>`, compensating FRR delta back to the backup, session re-resets, persistence, and a passing full validation suite.
2. Confirm health: `netops validate --suite full --env full`.
3. Find the cause from the failed step and its captured command output in the job's evidence bundle.
4. Fix the cause (intent, artifacts, or fabric health), then start again from a fresh plan:

   ```bash
   netops plan --env full --target all
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "<fix description>"
   netops execute <plan_id> --wait
   ```

5. If you must stop a running job, use `netops jobs cancel <job_id>`. Cancellation is cooperative: immediate before execution, otherwise between operations, followed by rollback if anything was written. Never kill the worker to stop a job.

Reference drill: `artifacts/evidence/milestones/slice-d/20261129T064650Z-68b0657c3f3f4f618577a59912b941a1` (postcheck failure injected on canary leaf1: GCU rollback plus compensating FRR, `ROLLED_BACK`, rollback validation 53/54 where the one failure is the injected one; leaf2, leaf3, spine1, spine2 received 0 writes).

## Stop / escalation conditions

- The job is `RECOVERY_REQUIRED`, or `ROLLED_BACK` but validation fails afterwards.
- A device outside `touched_devices` shows `changed: true`.
- The same plan content fails twice on the canary: stop deploying and review the intent change itself.
- Anyone proposes `config reload`, a container restart or Redis edits to "finish" the rollout.

## Evidence

- The job's bundle (`netops jobs show <job_id>` prints `evidence:`), which includes backups' digests, rollback details and validation results.
- `backups/<plan_id>/<device>/meta.json` (git-ignored, 0600; do not copy into evidence unredacted).
- A post-event `netops validate --suite full --env full` bundle.
- `netops evidence verify <bundle>` for each.
