# Runbook: credential and certificate rotation

Planned or emergency replacement of the secrets NetOps360 uses. All of them live outside Git (`secrets/`, `telemetry/secrets/`, `.env`; see `.gitignore`). Nothing here may put a secret on a command line, in a log, or in evidence.

| Credential | Where | Lifetime / owner | Supported rotation |
|---|---|---|---|
| API bearer tokens | `secrets/api_tokens.json` (SHA-256 hashes only, 0600) | no expiry | `netops api token create`, then remove the old entry from the file |
| Alertmanager webhook token (`alert-ingest`) | `telemetry/secrets/alertmanager_webhook_token` | no expiry | `make alertmanager-token` |
| gNMI lab CA | `secrets/pki/ca/` | 365 d | `netops pki init --rotate-ca` |
| gNMI server cert (per sonic-vm node) | `secrets/pki/servers/<name>/`; on the node `/etc/sonic/gnmi/{ca.cer,server.cer,server.key}` | 90 d | `netops pki server --force` + `netops telemetry gnmi-tls` |
| gNMI client cert (`netops360-collector`) | `secrets/pki/clients/<cn>/` | 90 d | `netops pki client --force` |
| SSH key to sonic-vm | `secrets/ssh/netops360_lab_ed25519`, pins in `tmp/ssh/known_hosts` | none | `netops ssh bootstrap` / `netops ssh forget` |
| Grafana admin password | `.env` (`GRAFANA_ADMIN_PASSWORD`) | none | `UNVERIFIED` (see Recovery F) |

sonic-vs nodes have no credentials at all (docker exec as root, accepted risk AR3).

## Symptoms

- Expiry approaching: `netops pki status` shows a near `notAfter`, or `NOT VERIFIED` after a CA change.
- gNMI clients fail with `tls: bad certificate` or `certificate has expired` ([gnmi-unavailable](gnmi-unavailable.md)).
- API returns 401 (unknown token) or 403 (wrong role). `netops_webhook_rejected_total{reason="unauthenticated"|"forbidden"}` rises and alerts stop opening incidents.
- `/ready` shows `tokens_configured: 0` or an error (503).
- A secret was exposed (pasted in chat, committed, shown in `docker logs`): emergency rotation. Known exposure: the vrnetlab launcher logs the sonic-vm node password (threat T23), and demo API tokens exist in `secrets/` (see `docs/progress.md`).
- No Prometheus alert covers certificate expiry or token age.

## Safe diagnostics

```bash
netops pki status                                   # subject, SAN, notAfter, verified against the CA; never keys
curl -s 172.31.250.1:8000/ready                     # tokens_configured: <n>
curl -s 172.31.250.1:8000/metrics | grep '^netops_webhook_rejected_total'
ls -l secrets/ secrets/pki secrets/ssh telemetry/secrets     # modes: dirs 0700, keys/tokens 0600
python3 -c "import json;[print(e['id'],e['identity'],e['roles'],e.get('created_at')) for e in json.load(open('secrets/api_tokens.json'))]"   # ids/roles only; the file holds hashes, not tokens
netops telemetry capabilities --env full-gnmi --device leaf3   # does the current client cert still work?
git status --short ; git check-ignore -v secrets/api_tokens.json telemetry/secrets/alertmanager_webhook_token
```

There is no `netops api token list` or `revoke`; the one-liner above is the read-only substitute.

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Leaf cert within 14 days of `notAfter` | Routine rotation | Recovery C (server) / D (client) |
| CA within 30 days of `notAfter`, or CA key exposed | Everything signed by it must be replaced | Recovery E |
| Token leaked or its holder left | Revoke that token only | Recovery A |
| Alertmanager token leaked or webhook 401/403 | Ingest token rotation | Recovery B |
| Admin token found in Alertmanager config | Misconfiguration (the webhook refuses `admin` with 403 by design) | Recovery B; revoke that admin token (A) |
| sonic-vm node redeployed, SSH refuses (host key changed) | Pinned key is stale | Recovery G |
| Secret found in Git history | Exposure, not just rotation | Rotate first, then stop and escalate (history rewrite/force-push is forbidden without the owner) |

## Recovery

A. **API token** (the API re-reads the token file when its mtime changes; no restart needed):

```bash
netops api token create --identity <person-or-service> --roles viewer,operator     # prints the token ONCE
```

Hand the token over out of band. Then delete the superseded entry (match by `id`) from `secrets/api_tokens.json` with an editor, keeping the file 0600 and valid JSON. Verify the old token now gets 401. Roles: `viewer`, `operator`, `approver`, `executor`, `alert-ingest`, `admin` (ADR-0013).

B. **Alertmanager webhook token**:

```bash
make alertmanager-token      # creates a new alert-ingest token and writes it in place (same inode, not printed)
```

Then remove the previous `alertmanager` entry from `secrets/api_tokens.json`. Whether the running Alertmanager picks up the changed `credentials_file` without a restart is `UNVERIFIED`; confirm with a real delivery (`netops_webhook_received_total` increases, no new `unauthenticated` rejections) and, if not, restart the stack with `make telemetry-up` after asking.

C. **gNMI server certificate** (writes to the node; ask first):

```bash
netops pki server --name leaf3 --ip <node-mgmt-ip> --force
netops telemetry gnmi-tls --env full-gnmi --device leaf3 --i-understand-this-writes
netops telemetry capabilities --env full-gnmi --device leaf3
```

`gnmi-tls` installs the files as `.cer`/`.key` (the sonic-gnmi YANG requires those suffixes), re-applies the GNMI tables through GCU, resets the systemd start counter and restarts gNMI once. Keep restarts under 3 per 1200 s.

D. **gNMI client certificate**: `netops pki client --cn netops360-collector --force`. Same CN and same CA, so nothing changes on the node; the client uses the new cert on its next connection.

E. **CA rotation**: `netops pki init --rotate-ca` moves the old CA to `secrets/pki/ca/retired-<serial>/` and creates a new one. Nothing trusts the old CA afterwards, so immediately redo C for every sonic-vm node and D for every client. Expect gNMI to be unavailable between the steps.

F. **Grafana admin password**: `netops telemetry init-env` only creates `.env` values when absent. Changing an existing Grafana admin password is `UNVERIFIED` in this repository (the env var seeds a new Grafana database only). Grafana is bound to 127.0.0.1.

G. **SSH to sonic-vm**: after a deliberate node redeploy, `netops ssh forget --address <node-ip>` then `netops ssh bootstrap --device <dev> --address <node-ip>` (reads the 0600 `secrets/sonic_vm_credentials` through an askpass helper). `netops lab redeploy-node` does both for its one node, and also reuses or re-issues the gNMI server cert (live test pending). Replacing the project key pair itself, and rotating the node's default password, have no command (`UNVERIFIED`; threat T23 is PARTIAL).

## Stop / escalation conditions

- A secret is in Git history or in a committed evidence bundle.
- The CA private key may have been copied.
- Rotation would lock out the only admin token (create and test the replacement before removing the old entry).
- The lab root password (accepted risk AR2) needs rotating: owner only.

## Evidence

- `netops pki status` before and after (metadata only).
- The `gnmi-tls-setup` bundle from step C and the negative checks (plaintext and unregistered CN refused).
- Token ids and roles before and after (never token values or hashes); the 401 proof for a revoked token.
- `netops evidence verify <bundle>`. Evidence passes through redaction, but read any file before sharing it.
