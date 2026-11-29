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
The GCU rc=2 "verifying patch updates" race also occurs on sonic-vm. The same readiness gate and postcondition handling apply. Node recovery for sonic-vm via `lab redeploy-node` is **not yet supported**: the node gets a new SSH host key, and gNMI comes back plaintext until `make gnmi-tls` runs.

## Revisit triggers
Upstream fixes the VS `switch_type`; `-i` disappears; we move to sonic-vm; FRR gains frr-reload in the image.
