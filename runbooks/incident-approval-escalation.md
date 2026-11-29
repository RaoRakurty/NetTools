# Runbook: incident approval and escalation

An alert opened an incident. Either a remediation plan is waiting for a human approval, or the incident was ESCALATED because automation correctly refused to act.

Pipeline (ADR-0016): Alertmanager webhook → dedup → incident per failure domain → read-only diagnosis → cause class → allowlisted action → immutable remediation plan → **approval** → locks and fencing → one bounded action → validation → RESOLVED → CLOSED when alerts clear. Alerts never execute configuration. `remediation_auto_execute` is `false`.

| Cause | Action | Outcome |
|---|---|---|
| `CONFIG_DRIFT` (port admin state) | `restore-port-admin-state` | Plan proposed, live-verified |
| `CONFIG_DRIFT` (owned FRR construct) | `reapply-owned-frr` | Plan proposed, live-verified |
| `PROTOCOL_FAILURE` | `reset-bgp-session` | Plan proposed; tested on the simulated fabric only |
| `LINK_FAILURE`, `DEVICE_UNREACHABLE`, `TELEMETRY_LOSS`, `MAINTENANCE`, `UNKNOWN` | none | **ESCALATED**, no plan, nothing written |

## Symptoms

- Any network alert (`NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`, `NetOpsConfigDrift`, `NetOpsSonicServiceDown`, `NetOpsDeviceUnreachable`, ...) followed by an incident in `netops incidents list --state active`.
- Incident state `AWAITING_APPROVAL` / `REMEDIATION_PROPOSED`: a plan exists and waits for you.
- Incident state `ESCALATED`: refused cause, failed diagnosis, plan could not be built, or the remediation job ended in a failed state.
- Incident stuck in `OPEN`: the worker is not running (it performs auto-diagnosis; see [worker-crash](worker-crash.md)).
- `netops_incidents_open{state=...}` shows the same. `NetOpsIncidentOpenTooLong` (warning) fires when the oldest incident not yet CLOSED is older than 30 minutes (`netops_incident_oldest_open_created_timestamp_seconds`). It goes to Alertmanager's `operator-attention` receiver, not the incident webhook, so it never opens an incident of its own; see it in Alertmanager (`127.0.0.1:9093`) or Grafana.

Measured lab timings (`milestones/slice-g/20261129T080526Z-41d6f33d7170`): alert firing 50.6 s after the fault, incident 65.7 s, plan proposed 89.1 s, RESOLVED at 215.3 s with a human approval in the loop.

## Safe diagnostics

```bash
netops incidents list --state active            # or: make incidents
netops incidents show <incident_id>             # devices, cause, action, plan, job, timings, alerts, transitions, diagnoses
netops incidents show <incident_id> --json
netops plans show <plan_id>                     # digest, targets, operations, prechecks, expiry
netops diff --plan <plan_id>                    # exactly what would be written
netops maintenance list
scripts/netops-ctl.sh status worker
netops lab health --env full
```

`netops incidents diagnose <incident_id>` is read-only towards devices, but it records a new diagnosis and can move the incident (`OPEN`/`ESCALATED` → `DIAGNOSING` → proposed or ESCALATED). `netops remediation plan <incident_id>` (or `make remediation-plan INCIDENT=<id>`) diagnoses and, if allowlisted, persists a plan; it writes nothing to devices.

Before approving, check for yourself that the diagnosis matches the device (examples for a port drift on leaf1 `Ethernet0`):

```bash
dx leaf1 redis-cli -n 4 HGETALL 'PORT|Ethernet0'        # CONFIG_DB admin_status
dx leaf1 redis-cli -n 0 HGETALL 'PORT_TABLE:Ethernet0'  # APPL_DB admin/oper
dx leaf1 vtysh -c 'show running-config'                 # for FRR drift
```

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Plan proposed; diff is one bounded operation that restores intent; you can explain how the drift happened or accept not knowing | Safe to approve | Recovery A |
| Diff contains more than the single expected action, or other devices | Not the bounded action promised | Do not approve; escalate |
| Cause of the drift is an active operator or tool | Remediation would fight a human | Do not approve; talk to them; consider a maintenance window |
| Action is `reset-bgp-session` | Not live-verified | Treat as escalation; needs explicit owner approval |
| Plan expired (1800 s) or job STALE | Fault changed or review was slow | `netops remediation plan <incident_id>` again |
| ESCALATED, `LINK_FAILURE` | Physical/virtual link; nothing to configure | [connectivity-failure](connectivity-failure.md), [bgp-failure](bgp-failure.md) |
| ESCALATED, `DEVICE_UNREACHABLE` | Node or services | [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| ESCALATED, `TELEMETRY_LOSS` | Monitoring fault | [stale-telemetry](stale-telemetry.md) |
| ESCALATED, `MAINTENANCE` | A window covers the device | [maintenance-window](maintenance-window.md) |
| ESCALATED, `UNKNOWN` or "diagnosis failed (fail closed)" | Automation cannot classify | Manual investigation; Recovery C |
| ESCALATED because `remediation job <id> ended <state>` | The fix failed | Follow the job: [mid-batch-deploy-failure](mid-batch-deploy-failure.md) / [rollback-failure](rollback-failure.md) |

## Recovery

A. **Approve and execute a remediation plan** (the approval binds to the digest you reviewed, is single use, and expires):

```bash
netops plans show <plan_id>
netops remediation approve <plan_id> --digest <digest> --reason "INC <incident_id>: restore intent"
netops remediation execute <plan_id> --wait        # worker executes; exit code mirrors the job state
netops incidents show <incident_id>                # RESOLVED, then CLOSED once alerts clear
```

Approver policy: the API/worker pin it in the job DB from their profile at start-up. Under `default` self-approval is refused, so the plan's creator cannot approve it; under `lab` it is allowed and flagged `[AUDIT FLAG: SELF-APPROVAL]`. The approving command's own `--profile` does not change it. A plan proposed by the worker has the worker as creator. The CLI records your OS account as the actor (`--actor`/`NETOPS360_ACTOR` may only restate it); to act under another identity use the API with that person's token. API equivalents need the `approver` and `executor` roles.

B. **Decline**: do nothing; the plan expires and its job goes STALE. If the plan was created but never queued and all member alerts resolve, the pending job is cancelled automatically. Record why you declined in the change or incident log.

C. **Escalated incident**: first take ownership, then fix the cause through the matching runbook:

```bash
netops incidents ack <incident_id> --note "looking at leaf3"   # API: POST /api/v1/incidents/<id>/ack (operator)
```

`ack` records `acked_by`/`acked_at`, an `acknowledged` event and an `incident.ack` audit event. It is not a state change, a second ack keeps the first owner, and a CLOSED incident cannot be acknowledged (exit 4).

When every member alert has resolved, the incident moves to CLOSED by itself. If you fixed something and want automation to re-evaluate before that, run `netops incidents diagnose <incident_id>`. If the incident must be closed by hand (for example an alert that will not resolve on its own after a verified manual recovery):

```bash
netops incidents close <incident_id> --reason "leaf3 redeployed; validation 50/50 bundle <id>"
# API: POST /api/v1/incidents/<id>/close {"reason": "..."} (operator)
```

Manual close is allowed **only from `RESOLVED` or `ESCALATED`**. Any other state (a plan awaiting approval, a remediation in flight) is refused with exit 4 / HTTP 409: decline or finish the remediation first. `--reason` is mandatory. The transition reason is `manual close: <reason>`, with a `manual-close` event and an `incident.close` audit event flagged `MANUAL_INCIDENT_CLOSE` (it records how many member alerts were still firing). Closing does not silence Alertmanager. If a member alert is still firing, the command warns, and a new episode of that alert opens a new incident. There is no command to assign an incident.

D. **Escalation path for people**: this lab has a single engineer and no paging integration (Alertmanager's only receiver is the NetOps360 webhook). Hand-off is manual: capture the evidence below and inform the lab owner. `UNVERIFIED`: any on-call or ticketing process.

## Stop / escalation conditions

- The plan diff is not exactly the bounded action for the diagnosed cause.
- The same incident domain reopens after a successful remediation (something keeps re-creating the drift: a second writer).
- The remediation job ends `ROLLED_BACK`, `FAILED` or `RECOVERY_REQUIRED`.
- You are asked to close an incident by hand while its member alerts are still firing and nobody can explain why.
- You are asked to enable `remediation_auto_execute` to save time. That is a policy change (ADR-0016 revisit trigger), not an operational step.
- Both members of a redundant pair are involved.

## Evidence

- `netops incidents show <incident_id> --json` (alerts, append-only transitions, events including `acknowledged`/`manual-close`, `acked_by`, diagnoses with their bundle paths, timings, closure evidence).
- The diagnosis bundle, the remediation plan (`netops plans show`), the approval line, and the job bundle (`netops jobs show <job_id> --steps`).
- `netops evidence verify <bundle>` for each bundle.
- Reference drills: `artifacts/evidence/milestones/slice-g/README.md` (config-drift-port, frr-drift, link-carrier-loss escalation).
