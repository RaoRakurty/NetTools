# NetOps360 runbooks

Operational procedures for the NetOps360 lab (community SONiC on Containerlab, `sonic-vs` primary, one `sonic-vm` for gNMI). Every command here exists in the repository at `cda55ad`; steps that could not be checked against code or evidence are marked `UNVERIFIED`.

Every runbook has the same six sections: **Symptoms**, **Safe diagnostics**, **Decisions**, **Recovery**, **Stop / escalation conditions**, **Evidence**.

## Index

| Area | Runbook | Typical alerts |
|---|---|---|
| Lab | [lab-startup-failure](lab-startup-failure.md) | none (CLI exit 4) |
| Lab | [sonic-service-unhealthy](sonic-service-unhealthy.md) | `NetOpsSonicServiceDown`, `NetOpsDeviceUnreachable` |
| Network | [bgp-failure](bgp-failure.md) | `NetOpsBgpNeighborDown`, `NetOpsUnexpectedBgpPeer` |
| Network | [route-missing](route-missing.md) | `NetOpsValidationFailure{check="routes"}` |
| Network | [connectivity-failure](connectivity-failure.md) | `NetOpsInterfaceDownUnexpected`, `NetOpsBgpNeighborDown` |
| Change | [stale-plan](stale-plan.md) | none (job `STALE`, exit 4) |
| Change | [mid-batch-deploy-failure](mid-batch-deploy-failure.md) | `NetOpsRecoveryRequired` (only if rollback fails) |
| Change | [rollback-failure](rollback-failure.md) | `NetOpsRecoveryRequired` |
| Change | [worker-crash](worker-crash.md) | `NetOpsWorkerDown`, `NetOpsJobStuck`, `NetOpsRecoveryRequired` |
| Change | [stuck-lock](stuck-lock.md) | `NetOpsRecoveryRequired`, `NetOpsJobStuck` |
| Telemetry | [gnmi-unavailable](gnmi-unavailable.md) | none (no gNMI rules exist) |
| Telemetry | [stream-disconnect](stream-disconnect.md) | none |
| Telemetry | [stale-telemetry](stale-telemetry.md) | `NetOpsTelemetryStale`, `NetOpsExporterDown`, `NetOpsCollectionErrors` |
| Telemetry | [prometheus-down](prometheus-down.md) | `NetOpsMonitoringTargetDown` (cannot fire for Prometheus itself) |
| Incidents | [alert-storm](alert-storm.md) | many; `NetOpsDeviceUnreachable` inhibits per device |
| Incidents | [maintenance-window](maintenance-window.md) | any, during planned work |
| Incidents | [incident-approval-escalation](incident-approval-escalation.md) | any alert that opened an incident; `NetOpsIncidentOpenTooLong` |
| Platform | [db-unavailable](db-unavailable.md) | `NetOpsJobStoreDown`, `NetOpsMonitoringTargetDown{job="netops-api"}` |
| Platform | [credential-cert-rotation](credential-cert-rotation.md) | none |
| Platform | [backup-restore](backup-restore.md) | none |
| Platform | [evidence-verification](evidence-verification.md) | none |

SLIs, SLOs and measured baselines are in [`docs/slo.md`](../docs/slo.md).

## Conventions

Run everything from the repository root as the lab operator (member of `docker` and `clab_admins`).

```bash
alias netops=.venv/bin/netops        # `netops` is not on PATH; `uv run --locked netops` is equivalent
export NETOPS360_PROFILE=lab         # lab profile: same DB, audited self-approval allowed (ADR-0012)
dx() { docker exec "clab-netops360-${LAB:-full}-$1" "${@:2}"; }   # dx leaf1 supervisorctl status
```

- `dx` is only a documentation shorthand for `docker exec clab-netops360-<env>-<device> ...` (ADR-0009). Containers are named `clab-netops360-<env>-<device>`.
- Without `--profile` or `NETOPS360_PROFILE` the CLI uses the `default` profile, which refuses self-approval. Make targets pass `--profile $(PROFILE)` (default `lab`) to every plan/snapshot/validate/worker/API/incident command.
- Self-approval is decided by the policy the API and worker pinned in the job DB from **their** profile at start-up (audit event `policy.self-approval`), not by the `--profile` of the approving command. The CLI acts as your OS account; `--actor`/`NETOPS360_ACTOR` may only restate it (security review F3, ADR-0012 addendum).
- Every live make target defaults to `LAB_ENV=full` (the normally running lab). `make lab-down` and `make validate` refuse the implicit default: pass `LAB_ENV=minimal|full` explicitly.
- Processes on the host: API and worker (`scripts/netops-ctl.sh start|stop|restart|status api|worker`, logs `tmp/run/api.log`, `tmp/run/worker.log`), exporter (`telemetry/exporter-ctl.sh start|stop|restart|status`, log `tmp/telemetry/exporter.log`). Prometheus, Alertmanager and Grafana run in compose project `netops360-telemetry`, bound to 127.0.0.1 (9090, 9093, 3000).

### CLI exit codes

`0` ok · `1` failed checks / rolled back · `2` usage · `3` generated drift (`generate --check`) · `4` fail-closed precondition (stale, unauthorized, refused approval, tampered plan, lab not running) · `5` `RECOVERY_REQUIRED`.

### Read-only diagnostics on docker-sonic-vs

`show ...` commands that call `sudo` fail on docker-sonic-vs. Use the same reads the platform uses (`src/netops360/sonic/client.py`):

| Need | Command (inside the container, via `dx <device>`) |
|---|---|
| Build identity | `cat /etc/sonic/sonic_version.yml` |
| Services | `supervisorctl status` (exit 3 just means "something is not RUNNING") |
| BGP | `vtysh -c 'show bgp ipv4 unicast summary json'`, `vtysh -c 'show bgp neighbors json'` |
| FRR route | `vtysh -c 'show ip route <prefix> json'` |
| FRR config | `vtysh -c 'show running-config'`, `cat /etc/frr/frr.conf` |
| Kernel | `ip -j addr`, `ip -j route show <prefix>`, `ip -j -s link` |
| CONFIG_DB (running) | `sonic-cfggen -d --print-data`; saved: `cat /etc/sonic/config_db.json` |
| Redis (READ-ONLY) | `redis-cli -n <db> KEYS '<pattern>'`, `redis-cli -n <db> HGETALL '<key>'` |

Redis database numbers: **APPL_DB 0, ASIC_DB 1, COUNTERS_DB 2, CONFIG_DB 4, STATE_DB 6**. COUNTERS_DB holds only name maps on this image (ADR-0010).

## Hard rules (apply to every runbook)

1. **Never write through Redis.** No `SET`/`HSET`/`DEL` on any DB. Redis is for reading only.
2. **Never `docker restart` (or stop/start) a sonic-vs node.** supervisord is not relaunched and the veth links are gone; the node is dead (ADR-0008). Recover one switch with `netops lab redeploy-node --env <env> --node <switch> --i-understand-this-is-disruptive` (`make lab-redeploy-node NODE=<switch>`): it recreates only that container with its links, bootstraps it and validates. For several nodes or a host, redeploy the lab and re-run the idempotent bootstrap.
3. **Never call `config reload` a rollback.** It needs systemd, is unusable on sonic-vs, and is disruptive elsewhere. Rollback is the job's own GCU `config rollback <checkpoint>` plus the compensating FRR delta, followed by validation.
4. **All writes go plan → approve → execute through the worker.** The worker is the only process that writes to devices. The other supported write paths are `netops lab bootstrap` (idempotent intent apply), `netops telemetry gnmi-tls` (sonic-vm gNMI TLS setup, explicit flag required) and authorized fault scenarios.
5. **No blind retries.** A job in `RECOVERY_REQUIRED` holds its device locks until an operator runs `netops recovery resolve <job_id> --note "<what was done>"`. That command validates the job's devices read-only (services, running == intended, BGP) and releases the locks only if every check passes; otherwise it refuses (exit 4) unless you add `--force --reason "..."`, which is audit-flagged. It never writes to devices. The job stays `RECOVERY_REQUIRED` (terminal) with a resolution record, and you re-plan to converge. `netops locks list` shows every lock row.
6. **Faults are opt-in.** Scenarios and `--inject-fault` need `NETOPS360_ALLOW_FAULTS=1` (for injected faults, on the worker process itself). Ask before running anything disruptive.
7. **One BGP writer per device** (ADR-0007): NetOps360 via native FRR. CONFIG_DB `BGP_*` tables stay empty.
8. **No secrets in commands, logs or evidence.**

## Standard evidence capture

Most live commands write a hash-manifested bundle to `artifacts/evidence/<UTC>-<id>/` and print its path.

```bash
netops snapshot create --env full            # read-only fabric state + bundle
netops validate --suite full --env full      # non-disruptive suite + bundle
netops jobs show <job_id> --steps            # transitions, steps, result, evidence path
netops incidents show <incident_id> --json
netops evidence verify <bundle-dir>          # exit 1 on any hash mismatch
make evidence-verify                         # newest bundle
```

Bundles carry the platform tag (`sonic-vs`, `sonic-vm`, `mock`). Numbers measured on virtual switches are not hardware claims.
