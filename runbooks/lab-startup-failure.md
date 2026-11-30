# Runbook: lab startup failure

`make lab-up` / `make lab-up-minimal` (= `netops lab up` then `netops lab bootstrap`) did not produce a healthy fabric.

## Symptoms

- `netops lab up` prints `FAIL CLOSED: ...` and exits 4. Known causes in code (`src/netops360/cli/lab.py`, `lab/lifecycle.py`):
  - `host too busy for lab bring-up: load average X > 3.5` or `MemAvailable Y GiB < 4.0`
  - `lab netops360-<env> partially running ([...]); run 'netops lab down' first`
  - generated artifacts stale or missing for the environment
  - `containerlab deploy failed (rc=N): ...` or `executable not found: containerlab`
- `netops lab bootstrap` ends `failed` or exits 5 (`RECOVERY_REQUIRED`), or reports a node "not ready after Ns".
- `netops lab status --env <env>` exits 1: `not deployed`, or a container is not `running`.
- No alert fires for a lab that never came up. If the exporter is already running you will see `NetOpsDeviceUnreachable` and, behind it, `NetOpsExporterDown`/`NetOpsTelemetryStale` only if the exporter itself is affected.

## Safe diagnostics

```bash
make doctor                                  # read-only host checks: uv, docker, containerlab, RAM, disk, load
netops lab status --env full                 # container state per node
netops lab health --env full                 # services + BGP per switch (needs all nodes running)
netops intent validate --env full            # exit 1 lists every violation
netops generate --env full --check           # exit 3 if artifacts/generated differs from intent
docker ps -a --filter name=clab-netops360-   # exited containers and their status
docker logs --tail 50 clab-netops360-full-leaf1
```

Per node, once the container is running:

```bash
dx leaf1 supervisorctl status
dx leaf1 cat /etc/sonic/sonic_version.yml            # expect branch 202511, build 1290417
dx leaf1 redis-cli -n 0 KEYS 'PORT_TABLE:PortInitDone'   # readiness gate: must exist
dx leaf1 redis-cli -n 4 KEYS 'PORT|*'                # CONFIG_DB ports present
```

The readiness gate (`SonicClient.readiness`) needs: all expected `PORT|*` keys in CONFIG_DB, `PORT_TABLE:PortInitDone` in APPL_DB, and `orchagent`, `intfmgrd`, `portmgrd` RUNNING.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| `host too busy` | EVE-NG labs share the 4 cores; bring-up would be unreliable | Wait or free host load; re-run `make doctor`. Do not bypass the check |
| `generate --check` exits 3 | Generated tree is stale or hand-edited | `netops generate --env <env>`, review the diff, retry |
| `partially running`, exactly one SONiC switch dead | One node died (for example after a `docker restart`) | Recovery C (single-node redeploy) |
| `partially running`, otherwise | Several nodes or a host died, or a previous deploy was interrupted | Recovery A (full redeploy) |
| All containers running, bootstrap fails "not ready" | SONiC services still starting, or a service crashed | Check `supervisorctl status`; if services are RUNNING, re-run bootstrap (idempotent). Otherwise [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| Bootstrap `failed`, first bundle shows redis not ready | Fail-closed gate worked (seen in `milestones/slice-b/20261129T052750Z-9a3299b1fb41`) | Re-run `netops lab bootstrap --env <env>` |
| Bootstrap GCU error mentioning `switch_type` | Normalization did not run or regressed (ADR-0008) | Stop: capture evidence, do not patch by hand |
| Bootstrap exits 5 | A write's postcondition was not met | Stop; see escalation |
| Image missing (`docker-sonic-vs:202511`) | Image not loaded on this host | Stop: image loads need the owner's approval (ADR-0006) |

## Recovery

A. **Full redeploy** (brings back any number of dead nodes; `docker restart` kills sonic-vs, so nodes are recreated, never restarted):

```bash
netops lab down --env full        # containerlab destroy --cleanup, this project's lab only
netops lab up --env full          # refuses if the host is busy or artifacts are stale
netops lab bootstrap --env full   # GCU + FRR, persist, verify; writes evidence
netops validate --suite full --env full
```

B. **Bootstrap only** when every container is running but configuration is incomplete: `netops lab bootstrap --env <env>`. A second run on a converged lab produces an empty diff and writes nothing (`milestones/slice-b/20261129T053255Z-b930b88a1bc1`).

After either path, restart the consumers that hold stale views if needed: `telemetry/exporter-ctl.sh restart`, `scripts/netops-ctl.sh restart api`.

C. **Single SONiC switch** while the rest of the lab runs: `netops lab redeploy-node --env <env> --node <switch> --i-understand-this-is-disruptive` recreates only that container through a Containerlab 0.83 single-node reconcile (links to running peers are kept), bootstraps only that node and runs the full validation suite. It refuses (exit 4) when another node is not running, the device is locked, the host is busy or artifacts are stale, and refuses hosts (exit 2). For a sonic-vm switch it also re-keys SSH and re-installs gNMI mutual TLS (live test pending). Details: [sonic-service-unhealthy](sonic-service-unhealthy.md) recovery 2a. `netops lab up` still refuses a partially running lab, and `containerlab deploy --node-filter` is rejected on a deployed lab, so do not try either for one node.

## Stop / escalation conditions

- Bootstrap exits 5 or reports a postcondition mismatch twice in a row.
- `netops lab redeploy-node` exits 5 (the reconcile failed part-way): do a full redeploy (recovery A), do not repeat the single-node path.
- `containerlab deploy` fails with a host networking or permission error (touching Docker daemon config, firewall or bridges needs the owner; ADR-0002).
- The SONiC version file does not show build 1290417.
- Anything that would require `sudo`, an image pull, `docker system prune` or manual veth repair.

## Evidence

- The bootstrap and validation bundles printed by the commands (`artifacts/evidence/<UTC>-<id>/`).
- `make doctor` output, `netops lab status --env <env>`, `docker logs --tail 200 <container>` for any node that exited.
- `netops evidence verify <bundle>` on each bundle before attaching it.
