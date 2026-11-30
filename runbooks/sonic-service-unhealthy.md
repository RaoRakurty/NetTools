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
| One switch dead (container not `running`, or running but `supervisorctl status` errors: supervisord gone, typically after a `docker restart`), every other node running | Single node lost | Recovery 2a: `netops lab redeploy-node` |
| Several nodes dead, or a host container dead | More than one node lost | Full redeploy: [lab-startup-failure](lab-startup-failure.md) recovery A |
| Only `bgpd` not RUNNING on a freshly deployed node | Bootstrap has not run | `netops lab bootstrap --env <env>` |
| `orchagent`, `syncd` or `redis-server` FATAL/EXITED on one switch | Control-plane pipeline broken; APPL_DB to ASIC_DB programming cannot be trusted | Recovery 2a (redeploy that node); do not restart single daemons by hand |
| One non-pipeline daemon EXITED, fabric validation otherwise passes | Degraded but forwarding | Capture evidence; recovery 2a in a maintenance window |
| Services all RUNNING but alert still firing | Exporter view stale or its read failed | [stale-telemetry](stale-telemetry.md) |
| Several devices at once | Host problem (load, memory, Docker) | `make doctor`; stop changes; see escalation |

## Recovery

1. Freeze change activity on the device: do not approve or execute plans that target it. Optionally declare a window so remediation is not proposed: `netops maintenance add --devices leaf1 --duration 3600 --reason "service recovery"`.
2. Dead node or broken pipeline. Restarting the container kills it (ADR-0008); the node is recreated instead.

   **2a. One switch** (every other node running, no job holds the device):

   ```bash
   netops jobs list                       # nothing executing against the node
   netops lab redeploy-node --env full --node leaf1 --i-understand-this-is-disruptive
   ```

   What it does (`lab/redeploy.py`, `lab/lifecycle.py`), failing closed (exit 4) before any change if generated artifacts are stale, another node is not running, the device has a lock or recovery hold, or the host is busy:
   - Containerlab 0.83 rejects `deploy --node-filter` on a deployed lab ("Node filter is not supported when reconciling deployed lab"). The command uses a single-node **reconcile** instead: it adds a `NETOPS360_REDEPLOY_GENERATION` env value for that node to the runtime copy `tmp/lab/<env>/topology.clab.yml` (the generated tree is untouched), previews with `containerlab deploy --dry-run -f json`, and proceeds only if the plan is "recreate exactly this node". Containerlab parks the node's dataplane interfaces and restores them on the new container, so links to the running peers and hosts are kept.
   - Then `containerlab deploy` (the only disruptive step), the readiness gate, bootstrap of **that node only** (GCU + FRR, persist, verify), and the non-disruptive full validation suite. One evidence bundle (`lab-redeploy-node-<node>`) with the plan, timings and every command.
   - **sonic-vm node** (`full-gnmi` leaf3; ADR-0008 addendum 2026-11-30, IMPLEMENTED, TESTED_OFFLINE, live test pending): the recreated VM has a new SSH host key, no project key and plaintext gNMI. So before the reconcile the command also checks that `ssh`/`ssh-keygen` are installed, that `secrets/sonic_vm_credentials` (0600) is valid, and that the lab CA exists (plus a reusable server cert, or the CA key to issue one). After the reconcile it forgets only that node's pinned host key, waits for the VM's sshd (`--vm-ssh-wait-s`, default 600) and installs the project key (like `netops ssh bootstrap`). Then it bootstraps the node, re-installs gNMI mutual TLS (reuses `secrets/pki/servers/<node>` if it is still valid for the node's name and IP, otherwise issues a new one like `netops pki server`; then the same steps as `netops telemetry gnmi-tls`), and validates. Afterwards restart the collector (`make gnmic-down gnmic-up`).
   - Exit codes: 0 validated, 1 bootstrap/gNMI TLS/validation failed (gNMI TLS failure: re-run `make gnmi-tls`), 2 unknown node or a host (hosts are refused; redeploy the lab), 4 refused, 5 the reconcile itself failed, or a recreated sonic-vm never became manageable over SSH (node state unknown: inspect it with `docker logs`, then do a full redeploy).
   - Measured on `leaf3` of the full lab (`artifacts/evidence/20261129T094331Z-119da17048ab`): container recreated in 2.1 s, bootstrapped at 60.6 s, validation 50/50 at 85.3 s; the peers were not restarted, `netops_config_drift` stayed 0 afterwards and the follow-up plan was empty. Expect a short `NetOpsSonicServiceDown{service="bgpd"}` (and its incident) while the new container boots; it resolves and the incident closes by itself. Declare a maintenance window first so no remediation is proposed.

   **2b. Anything else** (several nodes, a host, `redeploy-node` refused or exited 5): full redeploy, then bootstrap:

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
- Bootstrap and validation bundles after recovery (`redeploy-node` writes one bundle covering plan, recreate, bootstrap and validation); `netops evidence verify <bundle>`.
- The incident record if one was opened: `netops incidents show <id> --json`.
