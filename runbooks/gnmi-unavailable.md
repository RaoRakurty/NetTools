# Runbook: gNMI unavailable

A gNMI client cannot get Capabilities from a target, or the target's gNMI server is down or misconfigured.

Scope facts (ADR-0010, `artifacts/evidence/probe-gnmi-2026-11-29/`):

- **gNMI exists only on `sonic-vm`.** docker-sonic-vs ships no gNMI server; the intent validator rejects sonic-vs gNMI targets. "gNMI unavailable on leaf1 (sonic-vs)" is expected, not a fault.
- The only intent target is `leaf3` (172.30.100.23) in environment `full-gnmi`, a `sonic-vm` member of the full fabric (`make lab-up-gnmi`, then `make gnmi-tls`). The gate was re-run on it on 2026-11-29 (`artifacts/evidence/full-gnmi-2026-11-29/`); the earlier standalone probe node (`vm1`, 172.30.99.11) is not kept running.
- The polling exporter (docker exec for sonic-vs, key-only SSH for sonic-vm) is the production telemetry path and does not depend on gNMI.
- The long-running gNMI consumer is gnmic on the host (`telemetry/gnmic-ctl.sh`, `make gnmic-up|gnmic-status|gnmic-down`), one gRPC connection per subscription, Prometheus output on 172.31.250.1:9273 (job `netops-gnmi`).

## Symptoms

- `netops telemetry capabilities --device <dev>` or `make gnmi-capabilities` fails: `connection refused`, `context deadline exceeded`, or `error reading server preface: remote error: tls: bad certificate`.
- `netops telemetry probe` ends with a gate step `FAILED`.
- `... is not a gNMI target of environment <env> (telemetry.yml gnmi.targets)` (exit 4): wrong device/env, not an outage.
- Alerts: `NetOpsGnmiCollectorDown` (Prometheus cannot scrape gnmic, 30 s) and `NetOpsGnmiStreamSilent` (gnmic up but no `netops_gnmi_*` series for 2 m). Both are warnings: polling telemetry still covers every switch.

## Safe diagnostics

From the host (read-only):

```bash
netops pki status                                    # CA, server and client certs: SAN, notAfter, verified
netops telemetry capabilities --env full-gnmi --device leaf3
netops telemetry capabilities --env probe --device vm1 --address 172.30.99.11   # exploratory node, not from intent
netops telemetry capabilities --env full-gnmi --device leaf3 --plaintext        # security check: MUST fail once TLS is on
docker ps --filter name=clab-netops360- --format '{{.Names}} {{.Status}}'       # is the sonic-vm node running at all?
make gnmic-status                                    # collector process + number of netops_gnmi_* samples
tail -20 tmp/telemetry/gnmic.log                     # TLS / Unavailable errors per target (leaf3--port-status, leaf3--port-counters)
```

On the sonic-vm node (full SONiC, over SSH with the project key; these are the commands captured in the probe evidence):

```bash
S="ssh -F none -i secrets/ssh/netops360_lab_ed25519 -o UserKnownHostsFile=tmp/ssh/known_hosts -o BatchMode=yes -o IdentitiesOnly=yes admin@<node-ip>"
$S 'sudo systemctl status gnmi --no-pager -n 5'      # failed? "start-limit-hit"?
$S 'sudo docker ps --format "{{.Names}}"'            # is the gnmi container present?
$S 'sudo docker exec gnmi supervisorctl status'      # gnmi-native RUNNING?
$S 'sudo docker exec gnmi ps -eo args --no-headers'  # telemetry flags: --noTLS? --client_auth cert?
$S 'sudo ss -ltn'                                    # listener on :8080
$S 'sonic-db-cli CONFIG_DB hgetall "GNMI|gnmi"'      # client_auth true, user_auth cert, port 8080
$S 'sonic-db-cli CONFIG_DB hgetall "GNMI|certs"'     # paths under /etc/sonic/gnmi, ending .cer / .key
$S 'sonic-db-cli CONFIG_DB hgetall "GNMI_CLIENT_CERT|netops360-collector"'    # role gnmi_readonly
$S 'sudo ls -l /etc/sonic/gnmi'                      # ca.cer, server.cer (0644), server.key (0600)
$S 'sudo docker logs --tail 15 gnmi'
```

The exact `ssh` flag set mirrors `src/netops360/transports/ssh.py`; typing it by hand is `UNVERIFIED`.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Target is a sonic-vs node | No gNMI by design | Use the polling exporter; nothing to fix |
| No sonic-vm container running | Target not deployed | `make lab-up-gnmi` (lab owner decision; `full` and `full-gnmi` cannot run together), then Recovery A |
| `NetOpsGnmiCollectorDown`, gnmic not running | Collector process died | `make gnmic-up` (refuses a listen address outside 127/8 or 172.31/16); check `tmp/telemetry/gnmic.log` |
| `connection refused`, no listener, `FEATURE|gnmi` delayed after boot | Server not started yet (gNMI starts late on boot) | Wait and re-check; `wait_for_server` allows 180 s |
| `systemctl status gnmi` failed / start-limit hit | `gnmi.service` allows **3 starts per 1200 s** | Recovery A (resets the counter first) |
| Process runs with `--noTLS --allow_no_client_auth` | Default image state: **plaintext, unauthenticated on `*:8080`** (threat T22) | Recovery A now; treat as a security finding |
| `tls: bad certificate` with our client cert | CA mismatch, expired cert, or CN not in `GNMI_CLIENT_CERT` | `netops pki status`; then [credential-cert-rotation](credential-cert-rotation.md) |
| Server exits right after start, `GNMI|certs` paths do not end `.cer`/`.key` or files missing | YANG pattern / file problem | Recovery A re-installs files and tables |
| `x509: certificate is valid for ..., not <ip>` | Server cert SAN lacks the address in use | Re-issue: `netops pki server --name <dev> --ip <ip> --force`, then Recovery A |
| Capabilities OK, a path returns empty | Path not supported (for example wildcard `PORT_TABLE/Ethernet*` on APPL_DB) | Not an outage; use per-port paths from `intent/telemetry.yml` |

## Recovery

A. **Re-apply the lab TLS bootstrap** (writes to the node: installs CA/cert/key, GCU-patches `GNMI` and `GNMI_CLIENT_CERT` with a dry run first, runs `systemctl reset-failed gnmi` then `systemctl restart gnmi`, waits for the listener, then `config save -y` so TLS survives a reload, writes an evidence bundle). Ask first; it is a device write outside the change worker:

```bash
netops pki status
netops telemetry gnmi-tls --env full-gnmi --device leaf3 --i-understand-this-writes
netops telemetry capabilities --env full-gnmi --device leaf3      # expect gNMI 0.7.0, 10 models
```

Re-running is supported (`bundles/20261129T075940Z-...` is a passing re-run).

B. **Missing certificates on the host**: `make pki-init` (creates the CA and the `netops360-collector` client cert if absent), `netops pki server --name <dev> --ip <node-ip>`, then A.

C. **Node unreachable over SSH after a redeploy** (new host key): `netops ssh forget --env full-gnmi --device leaf3` then `netops ssh bootstrap --env full-gnmi --device leaf3 --wait-s 300` (uses the 0600 credentials file through askpass), then `netops lab bootstrap --env full-gnmi` and A. A redeployed sonic-vm boots with the factory CONFIG_DB: gNMI is plaintext again until A runs. If you redeployed only that node with `netops lab redeploy-node --env full-gnmi --node leaf3 --i-understand-this-is-disruptive`, these steps and A are already part of it (IMPLEMENTED, TESTED_OFFLINE; live test pending). Use C manually only after a full lab redeploy, or if `redeploy-node` exited 1 at the gNMI TLS step (then run A).

D. **Collector restart** after A or a lab redeploy: `make gnmic-down gnmic-up`; `make gnmic-status` should report about 140 samples for leaf3.

Do not restart gNMI repeatedly by hand: the fourth start inside 20 minutes is refused by systemd unless `reset-failed` is run first, which `gnmi-tls` and the probe do for you.

## Stop / escalation conditions

- Plaintext gNMI is reachable after Recovery A (`--plaintext` succeeds).
- GCU dry run rejects the TLS patch.
- The node needs a reboot or redeploy to proceed.
- CA key compromise or loss ([credential-cert-rotation](credential-cert-rotation.md)).

## Evidence

- The `gnmi-tls-setup` bundle printed by Recovery A (platform tag `sonic-vm`).
- `netops telemetry capabilities ...` JSON output; `netops pki status` (metadata only, never keys).
- The negative checks, as in `after-tls-negative.txt`: plaintext, no client cert, unregistered CN all refused.
- `netops evidence verify <bundle>`.
