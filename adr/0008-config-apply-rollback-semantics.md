# ADR-0008: Configuration apply / rollback semantics

- **Status:** Accepted (based on observation of the pinned image)
- **Date:** 2026-11-29

## Context
The spec prefers a validated incremental mechanism and checkpoint/rollback where verified. It forbids calling `config reload` a rollback and requires every write to be treated as potentially partial.

## Observed on docker-sonic-vs 202511 build 1290417
1. **GCU is present but blocked out of the box.** `start.sh` hard-codes `DEVICE_METADATA|localhost switch_type=switch`. The image's own `sonic-device_metadata.yang` only allows `chassis-packet|fabric|npu|voq|dpu|dummy-sup`, and "switch" was never allowed upstream (Fable source review: PRs #10006, #17311, #22878, #15695). Every patch fails, including one that removes the field, because the patch sorter loads the current config (`gcu-sa.txt`, `gcu-sa-2.txt`).
2. **Normalization through GCU itself works.** `config apply-patch -i /DEVICE_METADATA/localhost/switch_type` with a single `remove` op succeeds (`gcu3-sb.txt`). `-i` is a hidden option in sonic-utilities `61e324d0`. orchagent and portsyncd default an absent `switch_type` to `"switch"` (sonic-swss `177c7a00` `orchagent/main.cpp:183-206`), so removing it changes no behaviour.
3. **After normalization, strict GCU behaves well:**
   - YANG-validated `apply-patch` works.
   - `--dry-run` works.
   - `checkpoint` and `rollback` work.
   - Re-applying the same patch is a no-op with rc=0 (`gcu2-sa.txt`).
4. **Race:** patching about 5 s after ports appeared returned rc=2 at "verifying patch updates are reflected on ConfigDB", even though the change landed. The same patches pass on a settled node.
5. **`config save` and `write memory` persist inside the container FS.** `start.sh` re-merges `/etc/sonic/config_db.json` on start. However, **`docker restart` kills a sonic-vs node**: supervisord isn't relaunched and the veth links are gone (`persist-test.txt`, matching the NetPilot blog's report). `config reload` needs systemd and isn't usable here.

## Decision
**CONFIG_DB (ports, interfaces, loopbacks): GCU.**
- Bootstrap: wait until ready, then normalize `switch_type` once per container lifecycle. The step is idempotent and recorded in evidence.
- Change: back up (`sonic-cfggen -d --print-data`), `config checkpoint <plan-id>`, `apply-patch --dry-run`, `apply-patch`, then verify postconditions.
- Rollback: `config rollback <plan-id>`, then the full validation (config, services, BGP, reachability). It counts as successful only when validation passes.
- A nonzero rc with postconditions met is recorded as success-with-warning. A nonzero rc with postconditions unmet becomes RECOVERY_REQUIRED. There are no blind retries.

**FRR (BGP and policy): declarative vtysh apply (ADR-0007).**
- Back up `show running-config` before the change.
- Rollback is **compensating**: compute and apply the delta from current back to the backup for owned constructs, then validate. This is weaker than GCU's transactional checkpoint and is documented as such.

**Persistence:** `config save -y` and `vtysh write memory` after a successful change; evidence records SHA-256 of `/etc/sonic/config_db.json` and `/etc/frr/frr.conf`. "Persisted startup state" on sonic-vs means the container-FS files. It does **not** mean survival across a node restart, because that operation doesn't exist on this platform. Node recovery is: redeploy the node, then re-run the idempotent intent apply.

**Never** use direct Redis writes, and never call `config reload` a rollback.

## Consequences
- The CONFIG_DB side gets strong semantics (YANG validation plus checkpoint/rollback). The FRR side gets compensating semantics.
- The "stop SONiC node" fault scenario needs a redeploy-based restore path.
- The workaround depends on a hidden CLI flag. Revalidate on every image bump (a contract test captures `config apply-patch --help` and the normalization outcome).

## Verification evidence
`artifacts/evidence/probe-2026-11-29/` (gcu*.txt, cli.txt, persist-test.txt). Upstream: see `docs/research_sources.md` §4a.

## Addendum (hardening pass): single-node recovery
`netops lab redeploy-node --node X` recreates one dead sonic-vs node. Containerlab 0.83 refuses `deploy --node-filter` on a running lab, so the tool sets a per-node env value in the runtime topology copy, previews with `deploy --dry-run` (which must recreate only that node), deploys, then bootstraps and validates only that node. Live on leaf3: recreated in 2.1 s, back to 50/50 and drift 0 in 85.3 s total.

## Addendum (2026-11-29): sonic-vm
The GCU rc=2 "verifying patch updates" race also occurs on sonic-vm. The same readiness gate and postcondition handling apply. Node recovery for sonic-vm via `lab redeploy-node` was at first **not supported**: the node gets a new SSH host key, and gNMI comes back plaintext until `make gnmi-tls` runs.

## Addendum (2026-11-30): sonic-vm single-node recovery
Status: **TESTED_LIVE_VM.** Live on `full-gnmi` leaf3 (2026-11-30): recreate 61.8 s, SSH rekey 0.5 s, bootstrap done at 197.2 s, gNMI mTLS 22.2 s (server cert reused), validation 50/50, total 254.2 s (`milestones/slice-f-fabric/20261130T003109Z-afb0b361496f`).

**The first live attempt failed closed and found a readiness gap** (`20261130T002422Z-45ade3d274b6`): RECOVERY_REQUIRED at persist. On a freshly booted node, running CONFIG_DB still holds templated FEATURE states (`FEATURE|teamd|state` = `{% if not DEVICE_RUNTIME_METADATA['ETHERNET_PORTS_PRESENT'] %}...`). SONiC's feature daemon renders them moments later, so a `config save` in that window no longer matched running config. The FRR delta was empty and nothing failed to write. Fix: the readiness gate (`SonicClient.readiness`, used by every bootstrap and change precheck) now also requires `features_unrendered == []`, read with `sonic-cfggen -d --var-json FEATURE` (verified on sonic-vs and sonic-vm 202511). The second attempt passed.

`lab redeploy-node` now handles a sonic-vm target (in `full-gnmi`: leaf3). It picks the path from the node's effective platform kind in the generated environment. sonic-vs nodes keep the path described above unchanged. For a sonic-vm node the tool runs the steps of the fresh-deploy path (`make lab-up-gnmi`, then `make gnmi-tls`) for that one node. It calls the same library functions as those CLI commands:

1. Preconditions as above, plus a sonic-vm precheck before anything changes: `ssh` and `ssh-keygen` are installed, the 0600 credentials file is valid, and (if the node is a gNMI target) the lab CA exists and either the server cert can be reused or the CA key exists to issue a new one.
2. Reconcile preview and apply, same as sonic-vs.
3. Forget only that node's pinned host key in `tmp/ssh/known_hosts` (`netops ssh forget`).
4. Wait for the VM's sshd (`--vm-ssh-wait-s`, default 600 s; only connection-level errors are retried), install the project key using the credentials file, and prove key-only auth plus passwordless sudo (`netops ssh bootstrap --wait-s`).
5. Bootstrap that node only, same as sonic-vs.
6. Re-install gNMI mutual TLS. The existing `secrets/pki/servers/<node>` cert is reused if it chains to the current CA, is valid for at least 7 more days, has the node's IP and name in its SAN, and matches its key. Otherwise a new one is issued like `netops pki server`. The certs are installed, the GNMI tables applied through GCU, gNMI restarted, TLS with client auth verified, then `config save -y` (`netops telemetry gnmi-tls`).
7. Full validation.

Each phase is a result with timings in the one `lab-redeploy-node-<node>` evidence bundle (`vm-host-key-forget`, `vm-ssh-rekey`, `node-bootstrap`, `gnmi-server-cert`, `vm-gnmi-tls`, plus `redeploy_timings`).

Failure semantics. After the reconcile has started, the node's state is unknown:
- If the host key cannot be dropped, or the SSH rekey fails (no SSH within the wait, auth or host-key failure, no passwordless sudo), the result is **RECOVERY_REQUIRED (exit 5)**. The VM was recreated but cannot be managed at all, and the cause needs an operator.
- If the bootstrap fails, the result is exit 1 with validation skipped, as on sonic-vs.
- If gNMI TLS fails, the result is exit 1 with validation skipped. The node is reachable and bootstrapped, but gNMI may still serve plaintext. Re-run `make gnmi-tls`.
- No write is retried. Only the read-only wait for sshd polls.

## Revisit triggers
Upstream fixes the VS `switch_type`; `-i` disappears; we move to sonic-vm; FRR gains frr-reload in the image.
