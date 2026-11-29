# Runbook: SONiC service unhealthy

A required SONiC process on a switch is not RUNNING, or the whole switch stopped answering.

## Symptoms

- `NetOpsSonicServiceDown` (critical, `netops_sonic_service_up == 0` for 30 s), labels `device`, `service`.
- `NetOpsDeviceUnreachable` (critical, `netops_device_up == 0` for 30 s). It inhibits the BGP, interface, service, drift and validation alerts for that device.
- `NetOpsValidationFailure{check="services"}` (warning, 2 m).
- `netops lab health --env full` prints `[FAIL] services <device>`.
- Plans fail prechecks; an incident diagnosed `DEVICE_UNREACHABLE` is ESCALATED with no plan (ADR-0016).

Required services (`validation/live.py: REQUIRED_SERVICES`): `redis-server`, `syncd`, `orchagent`, `portsyncd`, `portmgrd`, `intfmgrd`, `fpmsyncd`, `zebra`, `bgpd`. `bgpd` is started by bootstrap (`supervisorctl start bgpd`, its `autostart` is false in the image).

## Safe diagnostics

```bash
netops lab status --env full                    # is the container itself running?
netops lab health --env full
dx leaf1 supervisorctl status                   # which program, which state (FATAL, EXITED, BACKOFF)
dx leaf1 cat /etc/sonic/sonic_version.yml
dx leaf1 redis-cli -n 0 KEYS 'PORT_TABLE:PortInitDone'
dx leaf1 redis-cli -n 0 HGETALL 'PORT_TABLE:Ethernet0'     # APPL_DB admin/oper status
dx leaf1 redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*'   # syncd still programming?
dx leaf1 ip -j addr
dx leaf1 vtysh -c 'show bgp ipv4 unicast summary json'     # fails if bgpd/zebra are down
docker logs --tail 100 clab-netops360-full-leaf1
```

Prometheus view:

```bash
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_sonic_service_up == 0'
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_device_up'
```

`supervisorctl tail <program>` is read-only and is the usual next look, but its use on this image is `UNVERIFIED`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Container not `running` in `lab status` | Node is dead (often after a `docker restart`/host event) | Redeploy: [lab-startup-failure](lab-startup-failure.md) recovery A |
| Container running, `supervisorctl status` errors | supervisord gone; same as a dead node | Redeploy |
| Only `bgpd` not RUNNING on a freshly deployed node | Bootstrap has not run | `netops lab bootstrap --env <env>` |
| `orchagent`, `syncd` or `redis-server` FATAL/EXITED | Control-plane pipeline broken; APPL_DB to ASIC_DB programming cannot be trusted | Redeploy the lab; do not restart single daemons by hand |
| One non-pipeline daemon EXITED, fabric validation otherwise passes | Degraded but forwarding | Capture evidence; schedule a redeploy in a maintenance window |
| Services all RUNNING but alert still firing | Exporter view stale or its read failed | [stale-telemetry](stale-telemetry.md) |
| Several devices at once | Host problem (load, memory, Docker) | `make doctor`; stop changes; see escalation |

## Recovery

1. Freeze change activity on the device: do not approve or execute plans that target it. Optionally declare a window so remediation is not proposed: `netops maintenance add --devices leaf1 --duration 3600 --reason "service recovery"`.
2. Dead node or broken pipeline: full redeploy, then bootstrap (the supported path; restarting the container kills it, ADR-0008):

   ```bash
   netops lab down --env full
   netops lab up --env full
   netops lab bootstrap --env full
   ```

3. Node up but unconfigured: `netops lab bootstrap --env full` (idempotent; bootstrap is the code path that starts `bgpd`).
4. Verify: `netops lab health --env full`, then `netops validate --suite full --env full` (50/50 expected on the full fabric).
5. Restart the exporter if it still shows the old container: `telemetry/exporter-ctl.sh restart`. End the maintenance window: `netops maintenance end <window_id>`.

Manually running `supervisorctl restart <program>` inside a switch is not a platform path and its side effects on orchagent/syncd state are `UNVERIFIED`; prefer the redeploy.

## Stop / escalation conditions

- The same service fails again after a clean redeploy and bootstrap (image or host defect; revisit ADR-0006).
- More than one switch affected at once, or both spines unhealthy (no redundancy left).
- A change job was running on the device when the service died: handle the job first ([mid-batch-deploy-failure](mid-batch-deploy-failure.md), [rollback-failure](rollback-failure.md)).
- Any temptation to fix state by writing Redis keys or by `config reload`.

## Evidence

- `supervisorctl status` output and `docker logs --tail 200` of the node, captured before the redeploy destroys them.
- `netops snapshot create --env full` if the other nodes are healthy (it needs every node running).
- Bootstrap and validation bundles after recovery; `netops evidence verify <bundle>`.
- The incident record if one was opened: `netops incidents show <id> --json`.
