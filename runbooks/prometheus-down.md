# Runbook: Prometheus down

Prometheus (compose project `netops360-telemetry`) is not scraping or evaluating rules, so no alert can fire and no incident can open.

## Symptoms

- `make telemetry-status` prints a non-OK `prometheus` line, or lists a target as down.
- `curl -s 127.0.0.1:9090/-/healthy` fails or times out. Grafana panels show "No data" for everything.
- `docker ps` shows `netops360-telemetry-prometheus-1` missing, restarting, or `(unhealthy)`.
- **No alert announces this.** `NetOpsMonitoringTargetDown` (warning, `up{job!="netops-exporter"} == 0` for 2 m) is evaluated by Prometheus itself, so it covers Alertmanager, Grafana and the API target (`netops-api`), not a dead Prometheus. There is no external dead-man's-switch in this lab.
- Side effect: existing alerts stop being re-sent. Alertmanager then treats them as resolved within minutes and sends `resolved` webhooks, so open incidents may move to RESOLVED/CLOSED although the fault persists (exact delay `UNVERIFIED`; it was not drilled).

## Safe diagnostics

```bash
make telemetry-status
docker ps -a --filter name=netops360-telemetry --format '{{.Names}} {{.Status}}'
docker logs --tail 50 netops360-telemetry-prometheus-1
curl -s 127.0.0.1:9090/-/healthy ; curl -s 127.0.0.1:9090/-/ready
curl -s 127.0.0.1:9090/api/v1/targets | head -c 2000        # health and lastError per target
curl -s 127.0.0.1:9090/api/v1/rules | head -c 600           # are rule groups loaded?
curl -s 127.0.0.1:9093/-/healthy                            # Alertmanager
curl -s 127.0.0.1:3000/api/health                           # Grafana
df -h "$(docker info --format '{{.DockerRootDir}}')"         # space for the TSDB volume (retention 15d / 2GB)
make telemetry-check                                        # promtool/amtool config+rule checks in the pinned images
```

`make telemetry-check` starts short-lived containers from the pinned images; it does not touch the running stack.

Expected targets (5): `netops-exporter` (172.31.250.1:9180), `netops-api` (172.31.250.1:8000), `prometheus`, `alertmanager`, `grafana`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Container absent or exited | Stack stopped (`make telemetry-down`, host reboot, crash) | Recovery A |
| Container restarting, log shows config or rule parse error | Bad `telemetry/prometheus/*.yml` | `make telemetry-check`; fix in Git; Recovery A |
| Log shows TSDB/WAL corruption or "no space left" | Storage problem on the `prometheus-data` volume | Stop; escalate (volume deletion needs the owner) |
| Prometheus healthy, `netops-exporter` target down | Exporter, not Prometheus | [stale-telemetry](stale-telemetry.md) |
| Prometheus healthy, `netops-api` target down | API stopped or bound to 127.0.0.1 only | `make api-up LISTEN=172.31.250.1:8000`; see [db-unavailable](db-unavailable.md) if `/ready` is 503 |
| Prometheus healthy, alerts firing in Prometheus but not in Alertmanager | Alertmanager down or unreachable | `docker logs --tail 50 netops360-telemetry-alertmanager-1`; Recovery A |
| Alerts in Alertmanager but no incidents | Webhook rejected (401/403) or API down | [credential-cert-rotation](credential-cert-rotation.md) (alert-ingest token); `netops_webhook_rejected_total` |
| Compose fails: `run netops telemetry init-env` | `.env` or the token file is missing | `netops telemetry init-env`, then Recovery A |
| Bridge `br-netops-tel` / subnet 172.31.250.0/24 conflict | Host networking | Stop; escalate (ADR-0002) |

## Recovery

A. **Bring the stack back** (idempotent; keeps volumes):

```bash
make telemetry-up          # init-env (creates missing local secrets only), docker compose up -d --wait, exporter start
make telemetry-status      # expect all OK and 5 targets up
```

Starting or stopping compose services is Docker mutation: ask the lab owner first unless this is an agreed recovery.

B. **After recovery, re-establish truth.** Give the rules one scrape plus their `for:` time (30 s to 5 m) to re-evaluate, then compare monitoring with the devices:

```bash
netops validate --suite full --env full        # the fabric's real state, independent of monitoring
netops incidents list                          # incidents closed during the blind window
curl -s 127.0.0.1:9090/api/v1/alerts
```

Reopen the investigation for any incident that closed only because Alertmanager timed its alerts out.

C. **While Prometheus is down**: treat telemetry as stale. Do not approve changes on the strength of dashboards. `netops lab health` and `netops validate` read devices directly and stay valid.

To stop the stack on purpose: `make telemetry-down` (stops the exporter, then `docker compose down`; volumes are kept).

## Stop / escalation conditions

- TSDB corruption, disk full, or anything that would need a volume to be removed (`docker system prune` and volume deletion are forbidden without the owner).
- Prometheus restarts in a loop with a config that passes `make telemetry-check`.
- Docker daemon or host network problems.
- Monitoring was blind for longer than a change window in which jobs ran: review those jobs' evidence by hand.

## Evidence

- `docker ps -a` status lines and the last 50 log lines of the failing service.
- `make telemetry-status` before and after; the time window of the outage (first failed scrape to first good one: `curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=changes(up[6h])'`).
- A post-recovery validation bundle and `netops evidence verify <bundle>`.
