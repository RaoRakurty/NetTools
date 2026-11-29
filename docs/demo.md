# NetOps360 final demo

This walks through the 25 items in `docs/project_spec.md` "Final demo", in order. Each item has four parts:

- **Commands**: what `scripts/demo.sh` runs.
- **Expected**: what should happen, and why.
- **Observed**: real output excerpts from the two runs recorded on 2026-11-29, with evidence path and UTC time.
- **Recorded**: milestone evidence shown instead of a live run, when the item was not executed live in that mode. The script labels these `SHOWN FROM RECORDED EVIDENCE`.

Nothing in this document is simulated output. Everything came from the live `netops360-full` lab (docker-sonic-vs 202511, build 1290417) or from earlier milestone bundles, and each excerpt names which.

## Running it

```bash
make demo                                                 # non-disruptive (default), about 2.5 min
DEMO_DISRUPTIVE=1 NETOPS360_ALLOW_FAULTS=1 make demo      # live faults + reversible intent change, about 16 min
DEMO_DISRUPTIVE=1 NETOPS360_ALLOW_FAULTS=1 DEMO_REBUILD_LAB=1 make demo   # + item 3 (destroys and rebuilds the full lab)
```

Prerequisites:

- full lab up (`make lab-up`);
- telemetry stack + exporter up (`make telemetry-up`);
- API up on 172.31.250.1:8000, which Alertmanager calls (`make api-up LISTEN=172.31.250.1:8000`).

The worker may be stopped. The demo starts it only when needed and stops it again.

**What "non-disruptive" means.**

- Every live step is a read, or a write to the local SQLite DB or the evidence dir.
- The one exception is item 14: the worker executes a plan with **0 operations**, which makes 0 device writes. The script refuses to execute it if the plan is not empty.

**What the disruptive mode adds, and how it cleans up.** It runs live, in addition:

| Items | What runs |
|---|---|
| 7 | The `fabric-isolation` scenario (both leaf1 uplinks shut, then restored). |
| 8, 10–12, 14b | A harmless intent change, deployed through the full pipeline, then reverted through a second plan/approve/deploy. |
| 18–19 | `uplink-failure`. |
| 20–24 | The `config-drift-port` drill (alert → incident → remediation plan → approval → execution). |

The intent change adds prefix set `DEMO_TEST_NET` = 198.51.100.0/24 (TEST-NET-2, never used in the lab) and rule `deny seq 25` to `FABRIC-IMPORT`:

- it changes FRR on all 5 switches (one prefix-list and one route-map entry);
- no intended prefix is matched, so reachability cannot change;
- a maintenance window is declared before intent is edited, because the exporter correctly reports running ≠ intended until the rollout completes.

The disruptive mode ends with:

- intent byte-identical to HEAD;
- `generate --check` clean;
- drift 0 and validation 50/50;
- no open incidents and the worker stopped.

If it is interrupted, an EXIT trap restores `intent/policies.yml`, regenerates, ends the maintenance window and stops the worker. It then warns that devices may need a converging plan.

**Evidence of a demo run** goes to `artifacts/evidence/demo/<UTC ts>/`:

| File | Contents |
|---|---|
| `transcript.txt` | Redacted with `netops360.evidence.redact`. |
| `steps.tsv` | Mode, status and seconds per item. |
| `bundles.txt` | The bundles the run wrote. |
| `manifest.json` | Bundle format v1 with SHA-256 per file. |

`netops evidence verify artifacts/evidence/demo/<ts>` works on it, and the script runs that verification after finalizing. Routine bundles are git-ignored. Curate a run into `artifacts/evidence/milestones/` if it should be committed.

## The two recorded runs

| Run | Mode | Result | Evidence |
|---|---|---|---|
| **N** | non-disruptive (`make demo`) | 25/25 ok, 09:03:51–09:06:20 UTC | `artifacts/evidence/demo/20261129T090351Z/` |
| **D** | disruptive (`DEMO_DISRUPTIVE=1 NETOPS360_ALLOW_FAULTS=1`) | 25/25 ok, 09:13:20–09:28:23 UTC | `artifacts/evidence/demo/20261129T091320Z/` |

Mode per item:

| # | Item | Run N | Run D |
|---|---|---|---|
| 1 | doctor | LIVE | LIVE |
| 2 | pinned SONiC build identity | LIVE | LIVE |
| 3 | minimal lab | RECORDED | RECORDED (needs `DEMO_REBUILD_LAB=1`) |
| 4 | full lab | LIVE | LIVE |
| 5 | six BGP adjacencies | LIVE | LIVE |
| 6 | host connectivity | LIVE | LIVE |
| 7 | bypass negative test | LIVE + RECORDED | **LIVE** |
| 8 | intent change | LIVE (git) + RECORDED | **LIVE** |
| 9 | deterministic generation | LIVE | LIVE |
| 10 | plan/diff | LIVE (empty plan) | **LIVE** (29 operations) |
| 11 | approval | LIVE (refusal) + RECORDED | **LIVE** |
| 12 | canary | RECORDED | **LIVE** |
| 13 | validation | LIVE | LIVE |
| 14 | no-op reapply | LIVE + RECORDED | LIVE (+ 14b revert, LIVE) |
| 15 | telemetry | LIVE | LIVE |
| 16 | Prometheus | LIVE | LIVE |
| 17 | Grafana | LIVE | LIVE |
| 18 | controlled link failure | RECORDED | **LIVE** |
| 19 | redundant forwarding | LIVE + RECORDED | **LIVE** |
| 20 | alert | LIVE (none firing) + RECORDED | **LIVE** |
| 21 | incident | LIVE (history) + RECORDED | **LIVE** |
| 22 | remediation plan | RECORDED | **LIVE** |
| 23 | approval/execution | RECORDED | **LIVE** + RECORDED (escalation case) |
| 24 | recovery validation | LIVE + RECORDED | LIVE + RECORDED |
| 25 | evidence verification | LIVE | LIVE |

Only item 3 was not executed live in either run. Recreating the minimal lab means destroying the running full lab, because both use 172.30.100.0/24 for management. That was out of scope for this session, so item 3 is shown from the Slice B bundles.

## Measured times (from evidence, not targets)

| What | Run D (live, 2026-11-29) | Earlier milestone evidence |
|---|---|---|
| Uplink failure leaf1/spine1: leaf-local convergence | **2.80 s** | 2.55 s (`slice-c-timers/…070305Z`) |
| … spine-side BGP detection (hold 9 s) | **7.96 s** | 9.56 s (`…070305Z`); 8.15 s for leaf3/spine2 (`…070123Z`) |
| … remote leaves at 1 path (FRR/kernel/APPL_DB/ASIC_DB) | **8.55 s** | 10.0 s |
| … restored to 2 paths | **3.43 s** | 4.12 s |
| … ping loss, 4 flows (all hashed via spine2) | **0/95 each** | worst case leaf3/spine2: 31/80 lost, 7.07 s gap (`…070123Z`) |
| Fabric isolation (both leaf1 uplinks): isolated / restored | **1.78 s / 3.95 s** | restore 9.47 s (`slice-c/…061250Z`) |
| config-drift-port: fault → alert firing | **55.7 s** | 50.6 s (`slice-g/…080526Z`) |
| … → incident created | **70.8 s** | 65.7 s |
| … → remediation plan proposed | **94.0 s** | 89.1 s |
| … → approved (human, by the demo) / execution requested | **97.7 s / 98.2 s** | 105.3 s / 127.3 s |
| … → job RUNNING / SUCCEEDED | **120.2 s / 186.3 s** | 148.0 s / 213.9 s |
| … → intent restored on device | **124.7 s** | 153.2 s |
| … → incident RESOLVED / CLOSED | **187.2 s / 190.9 s** | 215.3 s / 215.8 s |
| Change rollout, 5 switches, FRR only (canary + 3 batches) | **2 min 37 s** (approve 09:14:47.7 → SUCCEEDED 09:17:24.2); revert 2 min 33 s (09:19:23.3 → 09:21:55.9) | timers rollout with session resets: `slice-d/…065544Z` |
| No-op reapply (0 ops) | **about 71 s** from plan saved to SUCCEEDED (prechecks about 25 s + full post-validation about 44 s), 0 writes; N: 71.5 s, D: 70.7 s | `slice-d/…065912Z` |
| Worker SIGKILL → orphan classified | 4.87–4.97 s (lease 5 s, offline) | see `docs/performance.md` |
| Live exporter poll cycle (5 switches) | median 1.56 s (`perf/20261129T090734Z`) | |

Detection of the config drift is bounded by design:

- exporter poll: 15 s;
- Prometheus `for: 30s` on the interface and BGP rules;
- Alertmanager `group_wait: 15s`;
- `incident_settle_s` = 20 s.

The roughly 56 s to "alert firing" is that pipeline, measured end to end.

---

## 1. doctor

- **Commands:** `make -s doctor` (runs `python3 -I src/netops360/cli/doctor.py`; read-only).
- **Expected:** uv, venv Python 3.12, docker and socket, containerlab, memory, disk and load are all OK. Doctor never mutates anything.
- **Observed (N, 09:03:51Z):**
  ```
  uv               OK      uv 0.13.10 (x86_64-unknown-linux-gnu)
  python (venv)    OK      Python 3.12.16
  docker           OK      Docker version 29.10.1, build c48360f
  memory           OK      27.6 GiB available of 31.3 GiB
  load             OK      1.63 1.24 1.26 on 4 CPUs
  ```
  Run D: same checks, all OK.
- **Recorded:** none.

## 2. Pinned SONiC build identity

- **Commands:** `grep switch_image intent/fabric.yml`; `docker image inspect docker-sonic-vs:202511`; `docker exec clab-netops360-full-<sw> cat /etc/sonic/sonic_version.yml` for the 5 switches.
- **Expected:** intent pins the local tag `docker-sonic-vs:202511`. Every switch reports branch 202511, commit 199608ef8, asic `vs`.
- **Observed (N, 09:03:51Z):**
  ```
  10:  switch_image: "docker-sonic-vs:202511"
  sha256:917ac32e2840184dfcd05c2acdd90df0003ad84db4481ffd1eba27d81f5e04ee [docker-sonic-vs:202511]
  spine1  build_version: '' asic_type: vs commit_id: '199608ef8' branch: '202511' sonic_os_version: 13
  ... (identical on spine2, leaf1, leaf2, leaf3)
  ```
  The image's `build_version` field is empty. The build number 1290417 lives in `build_number:` (`build_number: 1290417`, read separately in this session). After the runs, the script was changed to print `build_number` and `build_date` instead of the empty field. The `sonic-identity` check of every validation bundle also records `build_number: 1290417`.
- **Recorded:** none needed. `slice-b/20261129T053334Z` shows the same identity per device.

## 3. Minimal lab

- **Commands (only with `DEMO_DISRUPTIVE=1 DEMO_REBUILD_LAB=1`):** `make lab-down LAB_ENV=full`; `make lab-up-minimal`; `netops lab validate --env minimal`; `make lab-down LAB_ENV=minimal`; `make lab-up`.
- **Expected:**
  - 1 spine, 2 leaves and 2 hosts come up and bootstrap to intent;
  - a second bootstrap is a no-op;
  - the Slice B gate passes, including the bypass negative test: with leaf's single uplink shut, the host ping must fail.
- **Observed:** not run live in either run. The full lab would have to be destroyed, because both labs use the 172.30.100.0/24 management network.
- **Recorded (shown in N and D):**
  - `milestones/slice-b/20261129T053100Z-6d72a3ba8995`: lab-bootstrap, passed, 11/11.
  - `…053255Z-b930b88a1bc1`: second bootstrap, passed, 11/11, empty diff.
  - `…053334Z-4cf56231eecf`: lab-validate, passed, **31/31**, 2026-11-29T05:33:54Z.

## 4. Full lab

- **Commands:** `netops lab status --env full`; `netops lab health --env full`.
- **Expected:** 8 containers running. On all 5 switches the 9 required services are RUNNING and every intended BGP peer is Established.
- **Observed (N, 09:03:53Z):** 8/8 running, "Up 3 hours". Health shows `[PASS] services-running` and `[PASS] bgp-established` for leaf1–3 and spine1–2, exit 0.
- **Recorded:** none.

## 5. Six BGP adjacencies

- **Commands:** `docker exec clab-netops360-full-spine{1,2} vtysh -c "show bgp ipv4 unicast summary"`; the sum of the exporter's `netops_bgp_neighbor_up`.
- **Expected:** each spine has 3 Established eBGP neighbors (AS 65001/65002/65003), each receiving 2 prefixes. That is 6 adjacencies, or 12 device-side views.
- **Observed (N, 09:03:55Z):**
  ```
  10.0.0.1  4  65001 ... 00:40:12  2  7 leaf1:Ethernet0
  10.0.0.3  4  65002 ... 02:07:42  2  7 leaf2:Ethernet0
  10.0.0.5  4  65003 ... 02:07:11  2  7 leaf3:Ethernet0      (spine1; spine2 likewise on .7/.9/.11)
  -- exporter: sum(netops_bgp_neighbor_up) = 12 (expected 12)
  ```
- **Recorded:** none.

## 6. Host connectivity

- **Commands:** `docker exec clab-netops360-full-host1 ping -c 3 -W 2 192.168.20.10` (and host1→host3, host2→host3).
- **Expected:** 0 % loss across the fabric (TTL 61 = host → leaf → spine → leaf → host), using the data interface eth1.
- **Observed (N, 09:03:55Z):** `3 packets transmitted, 3 packets received, 0% packet loss` for all three pairs, TTL 61, about 0.6–1.4 ms. Item 13 repeats this for all 6 directed pairs.
- **Recorded:** none.

## 7. Bypass negative test

- **Commands:** `docker exec clab-netops360-full-host1 ip route`. In D only: `netops scenario run fabric-isolation --env full --param leaf=leaf1`.
- **Expected:**
  - the host's default route points at its leaf (eth1), and the management eth0 carries only its connected /24;
  - with both leaf1 uplinks shut, every ping to and from host1 fails 100 %, which proves validation traffic cannot leak over the Docker management network;
  - after restore, ECMP and reachability return.
- **Observed:**
  - N (09:04:01Z): `default via 192.168.10.1 dev eth1` / `172.30.100.0/24 dev eth0 scope link`.
  - D (09:13:31Z, `artifacts/evidence/20261129T091331Z-6589525a5161`, passed): pre-checks passed, `config interface shutdown Ethernet0/Ethernet4` (0.58 s / 0.37 s), `[PASS] fabric-isolation-ping-fails` ×4, restore, `[PASS] expect:isolated-host-unreachable`, `[PASS] expect:restored-ecmp-and-reachability`. Isolated in 1.78 s, restored in 3.95 s.
- **Recorded (N only):** `milestones/slice-c/20261129T061250Z-7099a63c9fe5`, `validate --with-faults`, 96/96 including fabric-isolation, restore 9.47 s.

## 8. Intent change

- **Commands (D):** `netops maintenance add --devices spine1,spine2,leaf1,leaf2,leaf3 --duration 3600`; edit `intent/policies.yml` (scripted); `git diff`; `netops intent validate --env all`; `netops generate --env all`.
- **Commands (N):** `git show --stat 495af72`, the real ADR-0015 intent change.
- **Expected:** the change is a reviewable Git diff of `intent/`, followed by regenerated artifacts. Validation must still pass: no intended prefix may become denied.
- **Observed (D, 09:14:34Z):**
  ```
  maintenance ab1be5a2a4484b869dfce72e8841ef46 [...] until 2026-11-29T10:14:35.069Z
  +  - name: DEMO_TEST_NET # DEMO ONLY (reverted): TEST-NET-2, never used
  +      - { prefix: 198.51.100.0/24 }
  +      - { seq: 25, action: deny, match_prefix_set: DEMO_TEST_NET }
  intent OK: environment full (intent-sha256 ff3b1592…)      (was cf75e58d… at HEAD)
  ```
- **Observed (N, 09:04:02Z):** `495af72 Intent change: fabric BGP timers 3/9 (ADR-0015)`, 39 files: `intent/fabric.yml` plus the regenerated `artifacts/generated/*` plus code and tests.
- **Recorded (N):** `milestones/slice-d/20261129T065544Z-3d7c55df…`, change-execute succeeded, 191/191 (the 495af72 deployment).

## 9. Deterministic generation

- **Commands:** `netops generate --env all --check`; `netops generate --env full --output-dir <tmp>/gen-a` and `…/gen-b`; `diff -r`; `sha256sum` of the three `manifest.json` files.
- **Expected:** no drift on disk, two independent renders byte-identical, and the same manifest hash as the committed tree.
- **Observed (N, 09:04:02Z):**
  ```
  up to date: artifacts/generated/full (24 files) / full-gnmi (25 files) / minimal (17 files)
  diff -r ... [exit 0]
  08acf5d6f8022f5372880e4c82a2fb198dde5ecb45ba1ccff2bcec4655044ff6  (gen-a, gen-b, artifacts/generated/full)
  ```
  In D (09:14:36Z) the same check ran after the intent edit: `--check` clean, both renders identical.
- **Recorded:** none. The 5/50/500-switch determinism check across processes is in `docs/performance.md`.

## 10. Plan/diff

- **Commands:** `netops plan --env full --target all`; `netops diff --plan <id>`; `netops plans verify <id>`.
- **Expected:**
  - N: intent equals running, so the plan has 0 operations, approval `none`, and 45/45 prechecks.
  - D: frr-apply on all 5 switches with staging canary leaf1 → leaf2+leaf3 → spine1 → spine2. Spines are never in the same stage. The diff shows exactly the new prefix-list and route-map lines.
- **Observed:**
  - N (09:04:04Z): plan `6116215f…`, `changed: none`, `prechecks 45/45 passed`, `risk none  approval: none`, `operations 0 (0 writes)`, job state `APPROVED`. The digest was verified.
  - D (09:14:38Z, evidence `artifacts/evidence/20261129T091438Z-b6c94b43f397`):
    ```
    plan 2ebc03e28c38473cb19fa2dbaecf1674  digest a22bcc16…  risk medium  approval: single-approver
    stages     canary:leaf1 | batch-1:leaf2,leaf3 | batch-2:spine1 | batch-3:spine2
    operations 29 (15 writes)
    --- leaf1
      FRR       ip prefix-list DEMO_TEST_NET seq 10 permit 198.51.100.0/24
      FRR       route-map FABRIC-IMPORT deny 25
      FRR        match ip address prefix-list DEMO_TEST_NET
    ```
    The same 4 lines appear for leaf2, leaf3, spine1 and spine2.
- **Recorded:** none needed.

## 11. Approval

- **Commands:** `netops approve <id> --digest 000…0` (a refusal is expected). In D: `netops approve <id> --digest <real digest>`.
- **Expected:** an approval binds to the exact plan digest, so a wrong digest is refused with exit 4. Lab-profile self-approval is allowed but audit-flagged.
- **Observed:**
  - N (09:04:13Z): `REFUSED (ApprovalError): approval digest 0000… does not match plan 72d21416…` `[exit 4]`. The plan was empty, so no approval was needed.
  - D (09:14:46Z): the same refusal, then `approval 20b20244… for plan 2ebc03e2… digest a22bcc16… by rao; expires 09:44:38Z [AUDIT FLAG: SELF-APPROVAL]`.
- **Recorded (N):**
  - `slice-d/20261129T065544Z` (approved deployment);
  - `slice-d/20261129T064851Z-5d734995…`: status `stale`. An out-of-band change after approval meant PRECHECKING → STALE with 0 writes.

## 12. Canary

- **Commands (D):** `scripts/netops-ctl.sh start worker`; `netops execute <id> --wait`; `netops jobs show <job>`.
- **Expected:** the worker locks all 5 devices (fencing tokens), re-prechecks, and deploys canary leaf1 with a postcheck and a fabric stage gate. Only then does it touch leaf2/leaf3, then spine1, then spine2. It ends SUCCEEDED after full validation.
- **Observed (D, 09:14:47Z–09:17:24Z, job `05702389…`, evidence `artifacts/evidence/20261129T091452Z-05702389eddf4c4e9e5cf220863ecc73`, 191/191):**
  ```
  09:14:47.709Z  WAITING_APPROVAL -> APPROVED          rao: approval 20b20244…
  09:14:52.295Z  ACQUIRING_LOCKS  -> PRECHECKING       fencing tokens {'leaf1': 35, 'leaf2': 36, 'leaf3': 37, 'spine1': 38, 'spine2': 39}
  09:15:16.921Z  PRECHECKING      -> RUNNING           29 operations
  09:16:40.600Z  RUNNING          -> VALIDATING        all stages complete
  09:17:24.174Z  VALIDATING       -> SUCCEEDED         writes issued: 25
  ```
- **Recorded (N):**
  - `slice-d/20261129T064650Z-68b0657c…`: status `rolled_back`, 53/54. The one failure is the injected `leaf1:injected-postcheck-failure`. Canary leaf1 was rolled back, and the other 4 devices received 0 writes.
  - `…065544Z`: the successful timers rollout.

## 13. Validation

- **Commands:** `netops validate --suite full --env full`.
- **Expected:** 50/50 non-disruptive checks:
  - identity and interface mapping;
  - services, IPs and BGP;
  - routes in FRR, kernel and APPL_DB, plus ECMP in ASIC_DB;
  - running = intended and saved = running;
  - 6 host-ping directions.
- **Observed:**
  - N (09:04:16Z, `artifacts/evidence/20261129T090416Z-c1b9eb3a1624`): `50/50 checks passed`.
  - D (09:17:26Z, `…20261129T091726Z-4007bdddfc89`): 50/50 **with the demo deny rule deployed**. This proves running = (changed) intended.
- **Recorded:** none.

## 14. No-op reapply (and, in D, the revert)

- **Commands:** `netops plan --env full --target all`, then if it has 0 operations: `netops execute <id> --wait` (worker started and stopped by the script). In D, step 14b: restore `intent/policies.yml`; `netops generate --env all`; `git diff --exit-code -- intent artifacts/generated`; plan → diff → approve → execute; `netops validate --suite full`; `netops maintenance end`.
- **Expected:**
  - Re-planning the same intent gives 0 operations and needs no approval. Executing it issues 0 writes but still runs prechecks and post-validation.
  - The revert plan contains exactly the inverse lines and leaves the tree identical to HEAD.
- **Observed:**
  - N (09:04:41Z–09:06:00Z, job `01b99973…`, evidence `…20261129T090453Z-01b99973f17a4ef396f6ef1faeb59af8`): `PLANNED -> APPROVED system: empty change: no approval` … `RUNNING: 0 operations` … `SUCCEEDED writes issued: 0`.
  - D (09:17:51Z, job `bb2ad6ba…`, evidence `…20261129T091801Z-bb2ad6ba…`): 0 operations, `writes issued: 0`, `devices_unchanged` = all 5.
  - D 14b (09:19:14Z–09:21:55Z): `git diff --exit-code` printed nothing (exit 0, tree identical to HEAD). The revert plan `90270160…` diff is `no route-map FABRIC-IMPORT deny 25` / `no ip prefix-list DEMO_TEST_NET seq 10 …` on all 5 switches. Job `5fc331c4…` ended SUCCEEDED, writes issued 25 (evidence `…20261129T091923Z-5fc331c4…`, 191/191). Validation 50/50 (`…20261129T092158Z-565ba6690b1a`), and the maintenance window ended.
- **Recorded:** `slice-d/20261129T065912Z-bfc8d6e9…`, no-op second apply, 92/92, shown for comparison in both runs.

## 15. Telemetry

- **Commands:** `netops telemetry status`; `curl http://172.31.250.1:9180/metrics | grep …`.
- **Expected:** the exporter polls 5/5 devices; `device_up` = 1; established neighbors 2 per leaf and 3 per spine; drift 0 in both scopes.
- **Observed (N, 09:06:02Z):**
  ```
  OK    exporter      5/5 devices up
  OK    prometheus    targets alertmanager=up, grafana=up, netops-api=up, netops-exporter=up, prometheus=up
  netops_bgp_established_neighbors{device="spine1"} 3.0
  netops_config_drift{device="leaf1",scope="frr"} 0.0          (all 10 drift series 0.0)
  netops_collection_cycle_duration_seconds 1.536527856002067
  ```
  Run D (09:22:24Z, after the revert) showed the same.
- **Recorded:** none.

## 16. Prometheus

- **Commands:** `curl 127.0.0.1:9090/api/v1/targets`; PromQL `count(netops_bgp_neighbor_up == 1)`, `sum(netops_config_drift)`, `count(ALERTS{alertstate="firing"}) or vector(0)`; `/api/v1/rules`.
- **Expected:** 5 targets up, 12 BGP views up, drift 0, 0 firing alerts, 18 rules loaded.
- **Observed (N, 09:06:02Z):** targets alertmanager, grafana, netops-api, netops-exporter and prometheus all `up`; `= 12`, `= 0`, `= 0`; `rule groups 4, rules 18`.
- **Recorded:** none.

## 17. Grafana

- **Commands:** `curl 127.0.0.1:3000/api/health`; `GET /api/search?type=dash-db`. The admin credential is read from the git-ignored `.env` by a Python helper and never printed or placed on a command line.
- **Expected:** healthy, with 5 provisioned dashboards whose UIDs are stable.
- **Observed (N, 09:06:02Z):** `"database": "ok", "version": "13.3.2"` and these dashboards:

  | uid | title |
  |---|---|
  | `netops-automation` | Automation Operations |
  | `netops-bgp` | BGP and Routing |
  | `netops-interfaces` | Interface Analytics |
  | `netops-overview` | Network Operations Overview |
  | `netops-sonic-health` | SONiC Device Health |
- **Recorded:** none.

## 18. Controlled link failure

- **Commands (D):** `netops scenario run uplink-failure --env full --param leaf=leaf1 --param spine=spine1` (authorized by `NETOPS360_ALLOW_FAULTS=1`).
- **Expected:**
  - Shutting leaf1 Ethernet0 lets leaf1 converge locally in about 2–3 s.
  - The spine side only learns from the BGP hold timer (ADR-0015: 9 s), because sonic-vs admin-shutdown does not drop the veth carrier.
  - Remote leaves drop to 1 next hop in FRR, kernel, APPL_DB and ASIC_DB, then return to 2 after restore.
  - Measure, don't assume.
- **Observed (D, 09:22:25Z–09:23:47Z, `artifacts/evidence/20261129T092225Z-4651fc95eb08`, 51/51):**
  ```
  leaf1:bgp->spine1  0.98s   spine1:bgp->leaf1  7.96s   leaf1:asic_db 2.80s   leaf2:asic_db 8.35s   leaf3:asic_db 8.55s
  measured {'spine_detection_s': 7.963, 'leaf_local_converged_s': 2.797, 'failure_converged_s': 8.547, 'restore_converged_s': 3.434}
  ```
- **Recorded (N):**
  - `slice-c-timers/20261129T070123Z-93ca80fcf68a`: leaf3/spine2, spine detection 8.15 s, worst gap 7.07 s (31/80 pings lost on the flow hashed via spine2).
  - `…070305Z-27750b0c1630`: leaf1/spine1, 9.56 s, 0 loss.
  - Before ADR-0015 the same failure took 125–160 s (`slice-c/…060519Z`, `…060835Z`).

## 19. Redundant forwarding

- **Commands:** `docker exec clab-netops360-full-leaf1 vtysh -c "show ip route 192.168.30.0/24"`; `ip route show 192.168.30.0/24`.
- **Expected:**
  - Every remote prefix has two equal-cost next hops, one per spine, in both FRR and the kernel. ASIC_DB ECMP is checked by `ecmp-asic` in item 13.
  - Losing one uplink keeps reachability for flows hashed via the other spine. A flow hashed via the failed side is blackholed only until the spine detects the failure.
- **Observed:**
  - N (09:06:03Z):
    ```
    * 10.0.0.0, via Ethernet0, weight 1
    * 10.0.0.6, via Ethernet4, weight 1
    192.168.30.0/24 nhid 133 proto bgp metric 20  nexthop via 10.0.0.0 dev Ethernet0 / nexthop via 10.0.0.6 dev Ethernet4
    ```
  - D: during item 18 all 4 measured flows (host1↔host2, host1↔host3) were hashed via spine2 and lost **0/95** pings each. After restore, both next hops were back (`Last update 00:00:38 ago`).
- **Recorded (N):** `slice-c/20261129T060519Z-ae7843867037`, 0 of about 2,764 pings lost (0/691, 0/690, 0/692, 0/691).

## 20. Alert

- **Commands (D):** `netops scenario run config-drift-port --env full --param leaf=leaf1 --param spine=spine1 &` (worker started); the helper polls the incident store; `curl 127.0.0.1:9093/api/v2/alerts`.
- **Commands (N):** only the Alertmanager query.
- **Expected:**
  - The out-of-band `config interface shutdown Ethernet0` on leaf1 makes `NetOpsInterfaceDownUnexpected` and `NetOpsBgpNeighborDown` fire on both link ends.
  - Alertmanager delivers them to the API webhook with the alert-ingest token.
  - In N, nothing is firing.
- **Observed:**
  - N (09:06:04Z): `[]`.
  - D: fault injected at 09:24:11.696Z; alerts `startsAt 2026-11-29T09:25:07.384Z`; alert firing at +55.7 s. The Alertmanager API listed `BGP leaf1 -> spine1 (10.0.0.0) down`, among others.
- **Recorded (N):** `slice-g/20261129T080526Z-41d6f33d7170`, the same drill: alert at +50.6 s.

## 21. Incident

- **Commands:** `netops incidents show <id>` (D); `netops incidents list --limit 8` (N).
- **Expected:**
  - The 4 alerts from both ends of spine1–leaf1 correlate into **one** incident `link:spine1-leaf1`.
  - The worker diagnoses it read-only as `CONFIG_DRIFT`, because running CONFIG_DB has the port admin-down and intent says up.
- **Observed:**
  - D (09:25:48Z):
    ```
    incident 087e466bb2ba475ca3f83bac9910ddaf [AWAITING_APPROVAL] link spine1-leaf1
      devices ['leaf1', 'spine1']  cause CONFIG_DRIFT  action restore-port-admin-state
      timings {'alert_firing_to_incident_s': 15.15}
      09:25:22.534Z  -> OPEN  ·  09:25:42.632Z -> DIAGNOSING  ·  09:25:45.700Z -> REMEDIATION_PROPOSED  ·  -> AWAITING_APPROVAL
      CONFIG_DRIFT: leaf1: PORT admin_status of ['Ethernet0'] is down in running CONFIG_DB but up in intent
    ```
    Diagnosis evidence: `artifacts/evidence/20261129T092542Z-ccc0ac042790`.
  - N (09:06:04Z): 4 past drill incidents, all `CLOSED`, none open.
- **Recorded (N):** `slice-g/20261129T080526Z`.

## 22. Remediation plan

- **Commands (D):** `netops plans show <remediation plan>`.
- **Expected:** an immutable plan for the allowlisted action `restore-port-admin-state`, on leaf1 only, with low risk and single-approver approval: backup, checkpoint, one GCU op, postcheck, stage gate. Nothing executes without approval.
- **Observed (D, 09:25:48Z):**
  ```
  plan fe2751a16ed24abe894f59b300ca4c82  digest 0c0e6a1c…  creator netops-worker
  targets leaf1  changed: ['leaf1']  prechecks 10/10 passed  risk low  approval: single-approver
    3 remediation leaf1 gcu-apply {'action': 'restore-port-admin-state', 'ops': 1, 'ports': ['Ethernet0']}
  job 9861b3be33b2434992d85136f494a425 state WAITING_APPROVAL
  ```
- **Recorded (N):**
  - `slice-g/20261129T080754Z-40246084…`: remediation-execute succeeded, 93/93.
  - `…081059Z-ccec507e6cec`: frr-drift → `reapply-owned-frr`, closed at +289 s.

## 23. Approval/execution where appropriate

- **Commands (D):** `netops remediation approve <plan> --digest <digest>`; `netops remediation execute <plan> --wait`; then wait for the drill to finish.
- **Expected:**
  - The human approval binds to the digest, and the worker executes the job and validates it.
  - The incident goes RESOLVED once intent is restored, then CLOSED once the alerts resolve. The scenario's own restore is then a no-op.
  - "Where appropriate": a carrier-loss fault is classified LINK_FAILURE and **escalated**, never remediated.
- **Observed (D, 09:25:49Z–09:27:43Z):**
  ```
  approval de783a4e913b4f47a15d387bb777c6b1 for remediation plan fe2751a1… by rao
  09:25:51.924Z ACQUIRING_LOCKS -> PRECHECKING  fencing tokens {'leaf1': 50}
  09:27:18.020Z VALIDATING -> SUCCEEDED  writes issued: 5
  incident 087e466bb2ba475ca3f83bac9910ddaf now RESOLVED
  intent restored after 124.689s ... incident 087e466b -> CLOSED
  restore: intent already restored by the remediation pipeline (no-op)
  scenario config-drift-port: passed   (artifacts/evidence/20261129T092351Z-2cf427c31974, 42/42)
  ```
  Remediation job evidence: `artifacts/evidence/20261129T092551Z-9861b3be33b2434992d85136f494a425`.
- **Recorded (both runs):** `slice-g/20261129T081750Z-07a64a896c61`, link-carrier-loss: LINK_FAILURE, **ESCALATED** after 93.9 s, no plan and no write. Run N also shows `slice-g/20261129T080754Z`.

## 24. Recovery validation

- **Commands:** exporter `netops_config_drift`. In D: `netops validate --suite full --env full`. In N: `netops lab health` (item 13 already ran the suite). Count of incidents not CLOSED.
- **Expected:** drift 0 on all 10 series, 50/50, 0 active incidents.
- **Observed:**
  - D (09:27:44Z, `artifacts/evidence/20261129T092744Z-0b939aff61ea`): all drift series `0.0`, `50/50 checks passed`, `active incidents: 0`, worker stopped.
  - N (09:06:06Z): drift 0, health all PASS, 0 active incidents.
- **Recorded:** `slice-g/20261129T082621Z-ca993eb5788f`, post-drill validate-full 50/50.

## 25. Evidence verification

- **Commands:** `netops evidence verify <bundle>` for every bundle this run wrote and every `artifacts/evidence/milestones/*/2*` bundle.
- **Expected:** every file's SHA-256 matches its manifest, with no unlisted files.
- **Observed:** every verification exited 0, in both runs:
  - D (09:28:09Z): the 9 bundles it collected, plus all 25 milestone bundles (slices B, C, C-timers, D and G).
  - N (09:06:06Z): its 3 bundles plus the same 25 milestone bundles.
  - After finalizing, `netops evidence verify artifacts/evidence/demo/<ts>` printed `verified OK` for both demo bundles.
- **Recorded:** none.

## End state after run D (checked 09:29Z)

- `git status --porcelain intent artifacts/generated`: empty.
- `netops generate --env all --check`: up to date (3 envs).
- Validation 50/50 at 09:27:44Z; drift 0.
- No incidents active; maintenance window `ab1be5a2…` ended at 09:22:23Z.
- Worker not running; API running.
- `netops telemetry status`: all OK, exporter 5/5.

## Known gaps

- **Item 3 is not live.** It needs `DEMO_REBUILD_LAB=1`, which destroys the full lab; see above.
- **Some job bundles are not listed in `bundles.txt`.** The step-25 bundle collector matches `evidence bundle:` lines. The change and remediation job bundles appear in `jobs show` output as `evidence: <path>` instead, so they are cited above by path but were not in the run's `bundles.txt`. They verify individually: `…091452Z-05702389…` and `…091923Z-5fc331c4…` each verified OK, 191/191.
- **Approvals were self-approvals** under the lab profile, audit-flagged `[AUDIT FLAG: SELF-APPROVAL]`.
