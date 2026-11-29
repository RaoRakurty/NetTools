# Runbook: stale plan

A plan or its approval no longer matches reality, so the job ended `STALE` (or the approval/execute was refused) before anything was written. This is the system working as designed (ADR-0012).

## Symptoms

- `netops execute <plan_id> --wait` or `netops jobs wait <job_id>` exits **4**; `netops jobs show <job_id>` ends with `PRECHECKING -> STALE` (or `APPROVED -> STALE`).
- `netops approve` prints `REFUSED (ApprovalError): plan <id> expired at ...` and exits 4.
- `netops execute` prints `REFUSED (ReplayError ...)` or `REFUSED (ApprovalExpiredError ...)`.
- Worker log (`tmp/run/worker.log`): `STALE: <reasons>` or `plan expired before execution -> STALE`.
- No alert fires. `netops_jobs_total{state="STALE"}` increases.

Stale reasons produced by the executor (`deployment/executor.py: revalidate`):

| Reason text | Cause |
|---|---|
| `plan expired at ...` | Plan lifetime (`plan_expiry_s`, 1800 s) passed |
| `git_sha changed`, `git_dirty changed`, `intent_sha256 changed`, `generated_manifest_sha256 changed` | Repository, intent or generated artifacts changed after planning |
| `intent/generated artifacts changed or invalid` | Generated tree no longer loads or is not fresh |
| `targets no longer in environment` | Target removed from the environment |
| `device state changed since plan on [...]` | Out-of-band change in managed CONFIG_DB scope or owned FRR constructs |
| `precheck results changed since plan (failing now: [...])` | A precheck that passed at plan time fails now |
| `maintenance window <id> ... covers [...]` | Remediation plan only: a window was declared after planning |

## Safe diagnostics

```bash
netops jobs show <job_id>                 # transitions with the reason; result.stale_reasons; writes_issued
netops plans show <plan_id>               # digest, git SHA, intent/manifest digests, expiry, approvals
netops plans verify <plan_id>             # exit 4 = stored plan body was tampered with
netops plans list
git status --short && git log -1 --oneline
netops generate --env full --check        # exit 3 = generated artifacts drifted
netops intent validate --env full
netops maintenance list
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_config_drift == 1'
```

Confirm nothing was written: in `netops jobs show`, `result` carries `writes_issued_before_stale: 0` and `writes_issued: 0`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Plan expired | Review took longer than 30 min | Re-plan; if reviews routinely take longer, pass `netops plan --expiry <seconds>` |
| Git/intent/manifest digest changed | Someone committed, edited intent or regenerated | Confirm the change is intended, `netops generate`, re-plan |
| `git_dirty changed` | Uncommitted edits in the working tree | Commit or revert them, re-plan |
| Device state changed | Out-of-band write on a target | Find the writer first (drift alert, incident, audit). Then re-plan; the new diff shows what moved |
| Prechecks now failing | Fabric degraded since planning (session down, service down) | Fix health first: [bgp-failure](bgp-failure.md), [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| Maintenance window | Planned work in progress | Wait for `netops maintenance end`, then re-propose |
| `ReplayError` | Approval already consumed by an earlier execute | The first job is the real one: `netops plans show` to find it. Never re-approve to "retry" |
| `plans verify` exits 4 | Tampered plan row | Stop; integrity incident |

## Recovery

A STALE job is terminal and holds no locks. Nothing needs to be undone. Create a fresh plan and review it as new:

```bash
netops plan --env full --target <same targets>
netops diff --plan <new_plan_id>          # compare with what you approved before
netops approve <new_plan_id> --digest <new_digest> --reason "<why>"
netops execute <new_plan_id> --wait
```

The old approval cannot be reused: it is bound to the old digest and expires with the old plan.

Reference drill: `artifacts/evidence/milestones/slice-d/20261129T064851Z-5d7349950c1a4d6ab95c6e48a70b29ca` (out-of-band FRR change on leaf2 after approval, `PRECHECKING → STALE`, 0 writes).

## Stop / escalation conditions

- `netops plans verify` reports tampering, or a plan's stored digest differs from the one you approved.
- The same plan goes STALE repeatedly with `device state changed`: an unknown writer is active (ADR-0007 single-writer rule broken).
- A STALE job reports `writes_issued_before_stale` greater than 0. That must never happen; treat as a defect and freeze changes.
- Pressure to "just skip revalidation". There is no supported bypass.

## Evidence

- `netops jobs show <job_id> --steps` and the job's evidence bundle path (the STALE job writes one).
- `netops plans show` for both the stale and the replacement plan.
- If device state changed: `netops snapshot create --env full` and the drift query output.
- `netops evidence verify <bundle>`.
