# Runbook: maintenance window

Planned work on one or more switches (a change rollout, a lab redeploy, a fault drill) that will raise alerts. A declared window tells the incident pipeline not to "fix" what you are doing on purpose.

What a window does and does not do (`incidents/service.py`, `cli/incidents.py`):

- Diagnosis of an incident touching a covered device reports cause `MAINTENANCE`; the incident is ESCALATED with **no remediation plan** (ADR-0016).
- A remediation job whose plan was built before the window and covers a windowed device goes `STALE` at execution (`maintenance window <id> (<reason>) covers [...]`), with nothing written.
- It does **not** silence or inhibit Alertmanager. Alerts still fire, are delivered, and open incidents.
- It does **not** block normal change plans (`netops plan/approve/execute`). The guard applies to remediation plans only.
- It does not extend, pause or exempt anything in the change pipeline (locks, approvals, expiry).

## Symptoms

Use this runbook when:

- You are about to run something that will trip `NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`, `NetOpsSonicServiceDown`, `NetOpsDeviceUnreachable`, `NetOpsConfigDrift` or `NetOpsTelemetryStale` on known devices.
- Incidents appear with diagnosis `MAINTENANCE` and state ESCALATED (a window is active, possibly forgotten).
- A remediation job ended STALE with a maintenance reason.
- Remediation plans are no longer being proposed for a device and nobody knows why.

## Safe diagnostics

```bash
netops maintenance list                  # window_id, devices, starts/ends, active=, ended=, reason
netops incidents list --state active
netops incidents show <incident_id>      # diagnosis cause and the maintenance window it matched
netops jobs list                         # jobs in flight on the same devices
netops lab health --env full
curl -s 127.0.0.1:9090/api/v1/alerts | head -c 2000
```

The API equivalent for listing is `GET /api/v1/maintenance` (viewer token).

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Planned, disruptive work on specific switches | A window is appropriate | Recovery A before starting |
| Routine pipeline change (canary, batches) with only brief session resets | Alerts need 30 s `for:`; resets take about 2.1 s each | A window is optional; usually none needed |
| Work touches both spines or both uplinks of a leaf | Redundancy would be removed | Stop: split the work; a window does not make this safe |
| Active window whose work is finished | Stale window hides real faults from remediation | `netops maintenance end <window_id>` now |
| Incident ESCALATED as `MAINTENANCE`, but nobody is working | Forgotten or too-broad window | End the window, then re-diagnose (Recovery C) |
| Fault on a windowed device that is **not** part of the planned work | Real incident masked by the window | Handle it manually through the matching runbook |
| Window expired mid-work | Diagnosis resumes; plans may be proposed against your half-done work | Add a new window for the remaining time; do not approve those plans |

## Recovery

A. **Open a window** (minimum 60 s; devices are switch names, comma-separated):

```bash
netops maintenance add --devices leaf1,spine1 --duration 3600 --reason "CHG: ADR-0015 timer rollout"
netops maintenance list
```

Scope it to the devices actually touched and to a realistic duration. Remember that link alerts name both ends: for work on leaf1's uplink to spine1, cover both.

B. **Do the work through its own supported path**, with evidence:

```bash
netops snapshot create --env full            # before
# ... plan/approve/execute, or lab down/up/bootstrap, or an authorized scenario ...
netops validate --suite change --env full --before <snapshot_id> --plan <plan_id>   # after a change
netops validate --suite full --env full
```

C. **Close the window and clean up**:

```bash
netops maintenance end <window_id>
netops incidents list --state active
netops incidents diagnose <incident_id>      # ESCALATED -> DIAGNOSING: re-classify anything still open, now without MAINTENANCE
```

Incidents opened during the window close by themselves once every member alert has resolved (the worker and the webhook handler reconcile them). There is no manual "close incident" command.

D. **If alerts must be quiet for stakeholders**, that is an Alertmanager silence, which this platform does not manage (`UNVERIFIED`, see [alert-storm](alert-storm.md) step 4). Prefer leaving alerts visible: they are the record that monitoring saw the work.

## Stop / escalation conditions

- The planned work would change both members of a redundant pair at once.
- A critical alert fires on a device outside the window during the work: pause and investigate.
- The work ends with a job in `ROLLED_BACK`, `FAILED` or `RECOVERY_REQUIRED`: keep the window, follow [mid-batch-deploy-failure](mid-batch-deploy-failure.md) or [rollback-failure](rollback-failure.md).
- A window longer than the change's approval lifetime (1800 s by default) is being used to park unfinished work.

## Evidence

- `netops maintenance list` output showing the window's devices, reason, start and end.
- Before and after bundles from step B; the job bundle of the change itself.
- `netops incidents show <id> --json` for incidents raised inside the window (diagnosis `MAINTENANCE` proves the window was honoured).
- `netops evidence verify <bundle>`.
