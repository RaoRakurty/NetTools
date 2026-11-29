# Runbook: alert storm

Many alerts fire at once, or the same alerts are delivered again and again, and the incident pipeline is flooded or noisy.

## Symptoms

- Dozens of firing alerts in `curl -s 127.0.0.1:9093/api/v2/alerts`; many incidents in `netops incidents list --state active`.
- Typical shapes:
  - One dead switch: `NetOpsDeviceUnreachable` (critical) for that device. Alertmanager inhibits its `NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`, `NetOpsInterfaceErrors`, `NetOpsSonicServiceDown`, `NetOpsValidationFailure`, `NetOpsConfigDrift`, `NetOpsUnexpectedBgpPeer`. Its **neighbours** still raise `NetOpsBgpNeighborDown` and `NetOpsInterfaceDownUnexpected` for the links to it; these are not inhibited (different `device`).
  - Exporter down: `NetOpsExporterDown` (critical), which inhibits `NetOpsTelemetryStale`.
  - A change window: brief `NetOpsBgpNeighborDown` while sessions reset one at a time.
  - Lab redeploy: everything fires, then resolves.
- API metrics: `netops_webhook_rejected_total{reason="rate_limited"}` rising, `netops_webhook_deduplicated_total` rising, `netops_alert_events_total{outcome=...}`.

Built-in dampers: Alertmanager groups by `alertname, device` (`group_wait` 15 s, `group_interval` 1 m, `repeat_interval` 4 h, at most 50 alerts per webhook). The API dedups on fingerprint + status + startsAt, records whole-body replays as `replay`, and rate-limits the webhook per source with a token bucket (2 per second, burst 30; `config.py`). Incidents are keyed by failure domain (`link:<a>-<z>` or `device:<name>`), so both ends of a link land in one incident.

## Safe diagnostics

```bash
make telemetry-status
netops lab status --env full                       # one dead node explains most storms
curl -s 127.0.0.1:9090/api/v1/alerts | head -c 3000
Q='curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode'
$Q 'query=count by (alertname, severity) (ALERTS{alertstate="firing"})'
$Q 'query=count by (device) (ALERTS{alertstate="firing"})'       # is it one device?
$Q 'query=netops_device_up == 0'
curl -s 172.31.250.1:8000/metrics | grep -E '^netops_(webhook|alert_events|incidents_open)'
netops incidents list --state active
netops incidents show <incident_id>                # member alerts, domain, diagnosis, timings
netops maintenance list
netops jobs list                                   # is a change running right now?
```

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| All alerts share one `device`, `netops_device_up == 0` | One node down; the rest is fallout | [sonic-service-unhealthy](sonic-service-unhealthy.md); ignore inhibited children |
| `NetOpsExporterDown` plus stale alerts on every device | Monitoring fault, not a network fault | [stale-telemetry](stale-telemetry.md) |
| Alerts started when a job entered `RUNNING` and clear within seconds | Expected session resets of a change | Watch the job; no action |
| Storm began at a lab redeploy or bootstrap | Expected | Let alerts resolve; confirm with `netops validate` |
| Alerts on both spines or all leaves, devices up | Fabric-wide fault or host contention | `make doctor`; stop changes; escalate |
| `rate_limited` rejections rising | More than 2 webhook requests per second sustained from Alertmanager | Find why grouping is not containing it (new label cardinality?); Alertmanager retries, nothing is lost silently, but ingestion is delayed |
| `unauthenticated`/`forbidden` rejections rising | Token problem, not a storm | [credential-cert-rotation](credential-cert-rotation.md) |
| Same alert flapping (fires, resolves, fires) | Unstable link or 9 s hold timer under CPU pressure | [bgp-failure](bgp-failure.md); each new episode after closure opens a new incident |
| Many incidents `ESCALATED` | Causes are refused classes (link, device, telemetry, unknown) | Humans must handle them: [incident-approval-escalation](incident-approval-escalation.md) |
| Storm is caused by planned work | Missing maintenance declaration | [maintenance-window](maintenance-window.md) |

## Recovery

1. **Find the one root alert and fix that cause** through its runbook. The dependent alerts resolve on their own; incidents close when every member alert has resolved.
2. **Stop automation from adding load**: do not approve remediation plans during a storm until the root cause is known. Remediation plans re-check that "the fault is still present and nothing else differs" and go STALE otherwise, so a late approval is safe but usually pointless.
3. **Planned work**: declare it, so diagnosis reports `MAINTENANCE` and remediation is not proposed or executed: `netops maintenance add --devices <list> --duration <seconds> --reason "<text>"`. This does **not** silence Alertmanager.
4. **Silencing**: there is no NetOps360 command for Alertmanager silences, and `amtool` is not installed on the host. Creating a silence through the Alertmanager UI/API on 127.0.0.1:9093 is `UNVERIFIED` here and is a state change; ask first, set an expiry, and record it.
5. After the storm: `netops validate --suite full --env full`, then check that `netops incidents list --state active` is empty or explained.

Do not stop Alertmanager or the API to "quiet things down": resolved notifications would be lost and incidents would stay open or close for the wrong reason.

## Stop / escalation conditions

- No single root cause explains the alert set within 15 minutes.
- Both spines, or every uplink of a leaf, are implicated.
- Webhook rejections for `invalid_schema` or `body_too_large` appear (unexpected sender or config change).
- The rules or Alertmanager routing need to change to cope (that is a reviewed change to `telemetry/`, validated with `make telemetry-check`).

## Evidence

- The two `count by` query results at peak, and `curl -s 127.0.0.1:9093/api/v2/alerts`.
- Webhook counters before and after; `netops incidents show <id> --json` for each incident involved.
- Reference for expected ingestion behaviour: `artifacts/evidence/milestones/slice-g/20261129T081032Z-49eb0908df90` (14 real deliveries: 10 new_firing, 10 resolved, replay and duplicate handling, 401/403/422 cases).
- Post-storm validation bundle; `netops evidence verify <bundle>`.
