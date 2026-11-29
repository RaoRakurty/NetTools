# Runbook: stale telemetry

The polling exporter is not delivering fresh data for one or more switches. Automation must fail closed on stale telemetry, and dashboards must show gaps, not last values.

## Symptoms

- `NetOpsTelemetryStale` (warning): last complete poll of a device older than 60 s (4 poll intervals), held for 30 s. Label `device`.
- `NetOpsExporterDown` (critical): `up{job="netops-exporter"} == 0` for 30 s. It inhibits `NetOpsTelemetryStale` (same `lab` label).
- `NetOpsCollectionErrors` (warning): more than 2 failed reads of one `stage` (`reachability`, `ports`, `counters`, `bgp`, `routes`, `drift`) on a device in 5 m, held 5 m.
- `NetOpsDeviceUnreachable` (critical) when the exporter cannot exec into a device at all.
- `make telemetry-status` prints a non-OK exporter line or fewer than 5/5 devices up. Grafana panels show "No data".
- Incidents diagnosed `TELEMETRY_LOSS` are ESCALATED with no remediation plan (ADR-0016).

Measured drill (ADR-0010): after stopping the exporter, `NetOpsExporterDown` fired at +36 s and `NetOpsTelemetryStale` at +81 s; both resolved 9 s after restart.

## Safe diagnostics

```bash
make telemetry-status                         # exporter + Prometheus targets + Alertmanager + Grafana
telemetry/exporter-ctl.sh status
tail -n 50 tmp/telemetry/exporter.log
netops lab status --env full                  # are the switches themselves running?

Q='curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode'
$Q 'query=time() - max by (device) (max_over_time(netops_telemetry_last_success_timestamp_seconds[1h]))'   # age per device
$Q 'query=up{job="netops-exporter"}'
$Q 'query=netops_device_up'
$Q 'query=netops_collection_cycle_duration_seconds'       # baseline 1.5 to 3.8 s; interval is 15 s
$Q 'query=sum by (device, stage) (increase(netops_collection_errors_total[5m]))'
```

A one-shot poll outside the running exporter, to separate "exporter process" from "device reads" (read-only, prints the exposition and exits):

```bash
netops telemetry exporter --env full --once | grep -E '^netops_(device_up|collection_errors_total|telemetry_last_success)'
```

If one device is slow or failing, run the same reads the exporter does: `dx leaf1 supervisorctl status`, `dx leaf1 vtysh -c 'show bgp ipv4 unicast summary json'`, `dx leaf1 ip -j -s link`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Exporter not running | Process died or host rebooted | Recovery A |
| Exporter running, Prometheus target down | Listener or network path (172.31.250.1:9180 on bridge `br-netops-tel`) | Check the log for bind errors; compose network must exist: `make telemetry-up` |
| Exporter running, `--env` differs from the deployed lab | Wrong `TELEMETRY_ENV`; it polls containers that do not exist | Restart with the right env |
| One device stale, others fresh | That device is unreachable or its reads time out (device timeout 10 s) | `netops lab status`; [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| All devices stale, exporter up, cycle duration near or above 15 s | Host CPU contention (EVE-NG labs) | `make doctor`; reduce host load |
| All devices stale right after a lab redeploy | Exporter still holds the old generated view | Recovery A (restart) |
| Errors only in stage `drift` or `routes` | A specific read fails; other data still valid | Run that read by hand; if artifacts are stale, `netops generate --env full --check` |
| Prometheus itself unreachable | Different fault | [prometheus-down](prometheus-down.md) |

## Recovery

A. **Restart the exporter** (host process; read-only towards devices):

```bash
telemetry/exporter-ctl.sh restart             # ENV=full by default; LISTEN=172.31.250.1:9180
make telemetry-status
```

`make telemetry-up` does the same idempotently and also ensures the compose stack and its bridge exist (it runs `docker compose up -d --wait`).

B. **Device-side cause**: fix the device through its own runbook. Do not restart the exporter in a loop to clear a device alert.

C. **While telemetry is stale**: do not approve or execute changes. Plans take their own fresh device snapshot, but the change-validation snapshot records exporter health, and incident diagnosis for the affected devices is not trustworthy. If work must proceed, declare it: `netops maintenance add --devices <list> --duration <s> --reason "telemetry outage"`.

Confirm recovery: the age query drops below 30 s for every device, `NetOpsTelemetryStale` and `NetOpsExporterDown` resolve (about 9 s after restart in the drill), and any `TELEMETRY_LOSS` incident closes once its alerts resolve.

## Stop / escalation conditions

- The exporter exits immediately after start (see the last lines of `tmp/telemetry/exporter.log`).
- Stale for more than 15 minutes with no identified cause.
- Fixing it would need Docker daemon, firewall or bridge changes on the host (owner approval required).
- A panel or API consumer shows old values as current: that breaks threat-model mitigation T16 and is a defect.

## Evidence

- Output of the age query and `make telemetry-status` before and after.
- `tmp/telemetry/exporter.log` excerpt (contains no secrets by design; check before sharing).
- Alert timeline: `curl -s 127.0.0.1:9090/api/v1/alerts` and `curl -s 127.0.0.1:9093/api/v2/alerts`.
- If a device was at fault: `netops snapshot create --env full` after recovery, then `netops evidence verify <bundle>`.
