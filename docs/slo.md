# NetOps360 lab SLIs and SLOs

Service level indicators, measured baselines and proposed objectives for the NetOps360 lab. Companion to `runbooks/README.md`.

## Scope and honesty

- **Everything here is lab-only.** The platform is community SONiC 202511 (build 1290417) as `docker-sonic-vs` on Containerlab, on one 4-core host shared with EVE-NG, plus one `sonic-vm` node for gNMI. Timings from virtual switches say nothing about ASIC forwarding, line rate, optics, QoS or hardware convergence. No hardware claim is made or implied.
- **Baselines come first.** Each target below is derived from a number measured in this lab and cited by evidence path. Where nothing was measured, the target is marked *derived* (computed from configured intervals) or *proposed, unmeasured*.
- **Sample sizes are small.** Most timing baselines are one to three runs on one day (2026-11-29). Targets include headroom for that; they should be re-derived after more runs, not treated as statistics.
- Milestone bundles were recorded from a working tree with uncommitted changes (`git.dirty: true` in their manifests). They verify (`netops evidence verify`), but provenance is "local lab run", not "tagged release".
- Evidence paths are relative to `artifacts/evidence/`. `netops` means `.venv/bin/netops`.

Two kinds of objective are used:

- **Invariants** (integrity SLOs): target 100 %, error budget zero. One violation is a defect and freezes change activity until explained.
- **Timing SLOs**: a bound with a compliance ratio over a window, and an error budget.

## Summary

| # | SLO | Target | Baseline observed | Kind |
|---|---|---|---|---|
| I1 | Intent validation and generation are deterministic | 100 % | `generate --check` up to date on 3 envs; offline tests green | Invariant |
| I2 | Plan digests are reproducible and tamper-evident | 100 % | Stable component digests; no-op re-plan 0 operations | Invariant |
| I3 | Every write ends in validated success, validated rollback, or `RECOVERY_REQUIRED` | 100 % | 5 SUCCEEDED / 1 ROLLED_BACK / 1 RECOVERY_REQUIRED, each with evidence | Invariant |
| I4 | A stale or replayed approval never writes | 100 %, 0 writes | `PRECHECKING → STALE`, 0 writes | Invariant |
| I5 | Canary failure blocks the remaining deployment | 100 %, 0 writes elsewhere | 4 of 4 remaining devices: 0 writes | Invariant |
| I6 | Durable jobs and incidents survive API restart and worker crash | 100 % | Restart drill: identical state | Invariant |
| I7 | Evidence bundles verify | 100 % | All milestone bundles verify OK | Invariant |
| T1 | Telemetry freshness (per device) | age ≤ 35 s for 99 % of samples; never > 60 s unalerted | max 23.4 s over 3 h | Timing |
| T2 | Poll cycle duration | ≤ 7.5 s for 99 % of cycles | 1.5 to 3.8 s | Timing |
| T3 | Alert detection bound (state alerts, `for: 30s`) | firing ≤ 90 s after fault | 50.6 s | Timing |
| T4 | Stale-telemetry detection | ExporterDown ≤ 75 s, TelemetryStale ≤ 120 s, clear ≤ 45 s | +36 s, +81 s, clear 9 s | Timing |
| T5 | Alert → incident → plan | incident ≤ 30 s after firing; plan ≤ 60 s after incident | 15.1 s; 23.4 s | Timing |
| T6 | Incident closure (human approval in loop) | report only; drill target ≤ 300 s | 177 to 215 s | Report |
| N1 | BGP far-side failure detection | ≤ 12 s | 8.15 to 9.56 s | Timing, lab-only |
| N2 | Worst blackhole on single uplink failure | ≤ 12 s | 7.07 s | Timing, lab-only |
| N3 | Local convergence / restore / session reset | ≤ 5 s / ≤ 10 s / ≤ 10 s | 2.6 s / 3.1 s / about 2.1 s | Timing, lab-only |
| N4 | Fabric validation | 100 % of checks | 50/50 | Invariant |
| G1 | gNMI stream (sonic-vm) | report only | sync 0.06 s, update 0.43 s, reconnect 5.5 s | Report, sonic-vm only |

## Invariants

### I1. Deterministic intent validation and generation

- **SLI:** `netops intent validate --env all` exits 0 and prints the same `intent-sha256` on every run for the same tree; `netops generate --env all --check` exits 0 (exit 3 means the generated tree differs from intent).
- **Source:** CLI exit codes; `make ci-local`; `tests/unit/test_generation.py::test_intent_digest_ignores_formatting_comments_and_key_order`, `::test_intent_digest_changes_with_content`, `::test_check_detects_drift_and_stale_files`.
- **Baseline:** Slice A is TESTED_OFFLINE (`docs/implementation_status.md`). Re-run 2026-11-29 at `cda55ad`: validate exit 0 for `full`, `full-gnmi`, `minimal` (intent-sha256 `cf75e58d…4f30`); `generate --check` "up to date" for 24, 25 and 17 files.
- **Target:** 100 %. Byte-identical output for identical intent; any `--check` drift on the main branch is a violation.
- **Budget / alerting:** zero budget. Gate is CI (`ci-local`, PR workflow), not Prometheus. At runtime, `/ready` reports `generated_artifacts` and every job re-checks `intent_sha256` and `generated_manifest_sha256` (mismatch → STALE).

### I2. Reproducible, tamper-evident plan digest

- **SLI:** (a) for unchanged device state, two plans have equal `current_state_snapshot_digest`, `diff_digest` and `precheck_result_digest`; (b) `netops plans verify <plan_id>` exits 0 for every stored plan (exit 4 = tampered); (c) re-planning a converged fabric yields 0 operations.
- **Source:** `tests/unit/test_planning.py::test_plan_digest_stable_for_same_state`, `::test_snapshot_ignores_operational_state`; `tests/unit/test_job_store.py::test_plan_digest_stable_and_sensitive`, `::test_save_and_read_plan_verifies_digest`; `netops plans verify`.
- **Baseline:** `milestones/slice-d/20261129T065912Z-bfc8d6e9cbaf497ca2f5d8d46287649b` (no-op second apply: 0 operations, no approval needed, 0 writes); ADR-0012 status (tamper detection exercised).
- **Target:** 100 %. Note the full plan `digest` also covers `plan_id` and `expires_at`, so it is unique per plan by design; reproducibility is asserted on the three component digests.
- **Budget / alerting:** zero budget. A `TamperError` is an integrity incident (`runbooks/stale-plan.md`). No Prometheus rule.

### I3. Every write ends in a proven state

- **SLI:** for every job with `writes_issued > 0`, the terminal state is `SUCCEEDED` (post-validation passed), `ROLLED_BACK` (rollback validation passed) or `RECOVERY_REQUIRED` (locks held). `STALE` and `CANCELLED` must have `writes_issued = 0`. Measure with `netops jobs show <job_id>` (`result.writes_issued`, `final_state`) and `netops_jobs_total{state=...}`.
  - One documented exception shape: after a worker restart, a job whose completed devices all validated but whose rollout was incomplete ends `FAILED` with reason `interrupted after verified writes on [...]; not applied: [...]; re-plan`. The writes that happened are validated; the state is proven, the rollout is unfinished.
- **Source:** job store; `tests/unit/test_executor.py::test_failed_canary_rolls_back_and_blocks_the_rest`, `::test_rollback_failure_is_recovery_required`, `::test_partial_apply_is_recovery_required_not_retried`, `::test_cancel_after_canary_rolls_back`; `tests/unit/test_worker.py::test_worker_killed_mid_write_becomes_recovery_required`.
- **Baseline:** `milestones/slice-d/`: `…064650Z-68b0657c…` ROLLED_BACK (rollback validation 53/54, the one failure being the injected fault), `…064954Z-bbd279a0…` RECOVERY_REQUIRED (exit 5, locks held), `…065544Z-3d7c55df…` SUCCEEDED (191/191 checks). Live store on 2026-11-29: 5 SUCCEEDED, 1 ROLLED_BACK, 1 RECOVERY_REQUIRED (resolved), 1 FAILED, 5 STALE; `netops_jobs_stuck 0`.
- **Target:** 100 %; zero jobs left in a non-terminal executing state for more than `job_stuck_after_s` (900 s).
- **Budget / alerting:** zero budget. `NetOpsRecoveryRequired` (critical, immediate) and `NetOpsJobStuck` (warning, 5 m). Secondary objective, *proposed, unmeasured*: an unresolved `RECOVERY_REQUIRED` is acknowledged by an operator within one working session; `netops_jobs_recovery_required` returns to 0 only through `netops recovery resolve`.

### I4. Stale or replayed approvals never write

- **SLI:** jobs ending `STALE` have `writes_issued_before_stale = 0`; a second `execute` on a consumed approval is refused.
- **Source:** `tests/unit/test_executor.py::test_changed_state_after_approval_is_stale_nothing_written`, `::test_intent_artifacts_changed_after_approval_is_stale`, `::test_git_revision_changed_is_stale`, `::test_expired_plan_at_execution_is_stale`; `tests/integration/test_live_change.py::test_live_state_change_after_approval_goes_stale`.
- **Baseline:** `milestones/slice-d/20261129T064851Z-5d7349950c1a4d6ab95c6e48a70b29ca` (out-of-band FRR change after approval → `PRECHECKING → STALE`, 0 writes). ADR-0012: replay answered 409.
- **Target:** 100 %, 0 writes. **Budget:** zero. No alert; STALE is a normal, safe outcome and is counted, not paged.

### I5. Canary failure blocks the remaining deployment

- **SLI:** when the canary's postcheck fails, every non-canary target has `state_digests[device].changed = false` and 0 write steps.
- **Source:** `tests/unit/test_executor.py::test_failed_canary_rolls_back_and_blocks_the_rest`; `tests/unit/test_planning.py::test_order_canary_leaf_then_batches_spines_alone`.
- **Baseline:** `milestones/slice-d/20261129T064650Z-68b0657c3f3f4f618577a59912b941a1`: failure injected on canary leaf1; leaf2, leaf3, spine1, spine2 received 0 writes.
- **Target:** 100 %. **Budget:** zero. Alert linkage: none for `ROLLED_BACK`; `NetOpsRecoveryRequired` if the rollback itself fails.

### I6. Durable state survives restarts

- **SLI:** after an API restart, jobs, transitions, incidents, alerts and events read back identical; after a worker kill, the orphaned job is classified (never silently resumed or retried): no write started → STALE, write in flight → RECOVERY_REQUIRED, verified writes → validation only.
- **Source:** `tests/unit/test_incidents.py::test_restart_durability`; `tests/unit/test_worker.py::test_restart_before_any_write_is_stale`, `::test_restart_with_verified_writes_resumes_validation_only`, `::test_worker_killed_mid_write_becomes_recovery_required`; `/ready` (`job_store`, `worker_heartbeat_age_s`).
- **Baseline:** `milestones/slice-g/20261129T082608Z-38226d99d66c` (API restarted with an incident OPEN: state, alerts, events and transitions identical). ADR-0011: SIGKILL mid-write → RECOVERY_REQUIRED.
- **Target:** 100 %. **Budget:** zero.
- **Alerting gap:** `netops_job_store_up` and `netops_worker_heartbeat_timestamp_seconds` are exported but no rule uses them. Suggested rules (not yet in `telemetry/prometheus/rules/netops.yml`): `netops_job_store_up == 0 for 1m` (critical); `time() - netops_worker_heartbeat_timestamp_seconds > 60 for 2m` (warning). On 2026-11-29 the live heartbeat metric read 0 (no worker running) with no alert.

### I7. Evidence integrity

- **SLI:** `netops evidence verify <bundle>` exits 0.
- **Source:** `tests/unit/test_evidence.py` (tampered, missing, unlisted files; exit codes).
- **Baseline:** every bundle under `milestones/slice-b`, `slice-c`, `slice-c-timers`, `slice-d`, `slice-g` verified OK on 2026-11-29.
- **Target:** 100 % of committed bundles; every live write job has a bundle. **Budget:** zero. Limitation: manifests are hash lists, not signatures (`runbooks/evidence-verification.md`).

## Timing SLOs (platform)

Configured intervals that bound everything below: exporter poll 15 s, Prometheus scrape 15 s, rule evaluation 15 s, most state alerts `for: 30s`, Alertmanager `group_wait` 15 s, incident settle time 20 s.

### T1. Telemetry freshness

- **SLI (PromQL):**
  `time() - max by (device) (max_over_time(netops_telemetry_last_success_timestamp_seconds[1h]))`
  Compliance ratio over a day:
  `avg_over_time(((time() - max by (device) (max_over_time(netops_telemetry_last_success_timestamp_seconds[1h]))) <= bool 35)[1d:15s])`
- **Source:** polling exporter (`172.31.250.1:9180`) via Prometheus.
- **Baseline:** freshness is bounded by the poll interval plus a cycle of 1.5 to 3.8 s (ADR-0010). Live query on 2026-11-29 (not preserved in a bundle): worst age across devices 14.2 s at query time, 23.4 s maximum over the preceding 3 h.
- **Target:** age ≤ 35 s for ≥ 99 % of 15 s samples per device per day. Reasoning: worst expected age at evaluation = poll 15 s + cycle 3.8 s + scrape offset 15 s ≈ 34 s; observed maximum 23.4 s. Hard bound 60 s (4 × poll), which is the alert threshold.
- **Budget / alerting:** 1 % ≈ 14 min per device-day above 35 s. `NetOpsTelemetryStale` (age > 60 s for 30 s) is the fast-burn page; `NetOpsExporterDown` covers total loss. Budget exhausted → stop approving changes that rely on dashboards and follow `runbooks/stale-telemetry.md`.

### T2. Poll cycle duration

- **SLI:** `netops_collection_cycle_duration_seconds`; ratio `avg_over_time((netops_collection_cycle_duration_seconds <= bool 7.5)[1d:15s])`.
- **Baseline:** 1.5 to 3.8 s for 5 switches (ADR-0010). Live on 2026-11-29: 1.56 s current, 3.85 s maximum over 3 h.
- **Target:** ≤ 7.5 s for ≥ 99 % of samples (half the 15 s interval; about 2× the observed maximum, leaving room for host contention from EVE-NG labs).
- **Budget / alerting:** 1 %. No dedicated alert; `NetOpsCollectionErrors` (> 2 failed reads per device and stage in 5 m, for 5 m) and T1 catch the consequences. A sustained cycle above 15 s violates T1 by construction.

### T3. Alert-detection bound (network state alerts)

- **SLI:** time from fault injection to the alert reaching `firing`, for `NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`, `NetOpsSonicServiceDown`, `NetOpsDeviceUnreachable` (all `for: 30s`). Fault time comes from the scenario bundle; firing time from the incident's first alert `startsAt` plus `for`, or `ALERTS_FOR_STATE{alertname="..."}` in Prometheus.
- **Source:** scenario runs (`netops scenario run`, needs `NETOPS360_ALLOW_FAULTS=1`; never in CI).
- **Baseline:** 50.6 s (`milestones/slice-g/20261129T080526Z-41d6f33d7170`, config-drift-port drill). Design bound from the rules file: poll ≤ 15 + scrape ≤ 15 + eval ≤ 15 + for 30 ≈ 75 s.
- **Target:** ≤ 90 s (design bound 75 s plus one 15 s interval of jitter). `NetOpsConfigDrift` and `NetOpsValidationFailure` use `for: 2m`: *derived* target ≤ 180 s (bound 165 s); not separately measured (ADR-0016 only notes that FRR drift detection is slower).
- **Budget / alerting:** measured per drill, not continuously. Two consecutive drills over target → treat as a regression (check T1 and T2 first).

### T4. Stale-telemetry detection

- **SLI:** time from exporter stop to `NetOpsExporterDown` firing and to `NetOpsTelemetryStale` firing; time from exporter restart to both resolving.
- **Baseline:** ExporterDown +36 s, TelemetryStale +81 s, resolved 9 s after restart (ADR-0010 verification evidence; `docs/implementation_status.md` Slice E).
- **Target:** ExporterDown ≤ 75 s (design bound 60 s: scrape 15 + eval 15 + for 30); TelemetryStale ≤ 120 s (design bound about 105 s: threshold 60 + for 30 + eval 15); both clear ≤ 45 s after restart (one poll + scrape + eval).
- **Budget / alerting:** per drill. Unit guard: `tests/unit/test_telemetry_stack.py::test_stale_rule_survives_exporter_outage`.

### T5. Alert to incident to proposed plan

- **SLI:** from `netops incidents show <id>` timings: (a) alert firing → incident opened; (b) incident opened → remediation plan persisted.
- **Baseline:** one drill (`…080526Z-41d6f33d7170`): alert 50.6 s, incident 65.7 s, plan 89.1 s after the fault, so (a) 15.1 s and (b) 23.4 s.
- **Target:** (a) ≤ 30 s (group_wait 15 s plus delivery, 2× observed); (b) ≤ 60 s (settle 20 s plus read-only diagnosis; about 2.5× observed). (b) requires a running worker.
- **Budget / alerting:** per drill. Health signals: `netops_webhook_rejected_total`, `netops_incidents_open{state="OPEN"}` staying above 0. No rule exists on incident age (*proposed*: `netops_incidents_open{state="OPEN"} > 0 for 5m`).

### T6. Incident closure (report only)

- **SLI:** fault → incident RESOLVED/CLOSED.
- **Baseline:** 177 to 215 s with a human approval in the loop (ADR-0016; 215.3 s in `…080526Z-41d6f33d7170`).
- **Target:** none binding, because a person's review time dominates and must not be rushed. Drill target ≤ 300 s as a sanity bound. Escalated causes (`LINK_FAILURE` and others) have no closure objective.

## Network behaviour SLOs (lab-only, virtual switches)

These describe the fabric with ADR-0015 timers (keepalive 3 s, hold 9 s) on docker-sonic-vs over Containerlab veth links. On this platform an admin shutdown does not drop carrier at the peer, so far-side detection is the hold timer by construction. Hardware with loss-of-light detection or BFD would behave differently. **Do not quote these as device performance.**

### N1. Far-side BGP failure detection

- **SLI:** time from `config interface shutdown` on a leaf uplink to the spine declaring the session down (`uplink-failure` scenario measurement).
- **Baseline:** 8.15 s (leaf3/spine2, `milestones/slice-c-timers/20261129T070123Z-93ca80fcf68a`) and 9.56 s (leaf1/spine1, `…070305Z-27750b0c1630`). Before the timers: 160.6 s and 125.6 s (`milestones/slice-c/`).
- **Target:** ≤ 12 s (hold 9 s plus one 3 s keepalive interval for scheduling jitter and measurement granularity; one sample already exceeds 9 s).
- **Budget / alerting:** per scenario run. Continuous guard: all 12 session views negotiate hold 9000 ms (checked by validation after the rollout, `milestones/slice-d/20261129T065544Z-3d7c55df…`). A drift back to 180 s would surface as `NetOpsConfigDrift{scope="frr"}`.

### N2. Worst blackhole on a single uplink failure

- **SLI:** longest continuous ping loss for any host pair during `uplink-failure` (pings every 0.2 s).
- **Baseline:** 7.07 s (31 pings; leaf3/spine2). None on leaf1/spine1 (flows hashed via the other spine; 0/2764 lost in the earlier run `milestones/slice-c/20261129T060519Z-ae7843867037`). Before the timers: 159.9 s.
- **Target:** ≤ 12 s (bounded by N1).

### N3. Local convergence, restore and session reset

- **Baseline:** leaf-side convergence 2.6 s; restore to 2 ECMP paths 3.1 s (`milestones/slice-c/20261129T060519Z-ae7843867037`); planned session reset re-established in about 2.1 s (`milestones/slice-d/20261129T065544Z-3d7c55df…`).
- **Target:** ≤ 5 s, ≤ 10 s and ≤ 10 s respectively (2× to 5× the single observations; the reset bound also keeps planned resets well under the 30 s alert `for:`).

### N4. Fabric validation

- **SLI:** `netops validate --suite full --env full` passed/total; continuously, `min(netops_validation_success)` and `max(netops_config_drift)`.
- **Baseline:** 50/50 non-disruptive (`milestones/slice-c/20261129T062121Z-236d5a65f5e7`, `milestones/slice-g/20261129T082621Z-ca993eb5788f`); 96/96 with faults (`milestones/slice-c/20261129T061250Z-7099a63c9fe5`); minimal env 31/31 (`milestones/slice-b/20261129T053334Z-4cf56231eecf`).
- **Target:** 100 % of checks outside declared maintenance windows; drift 0.
- **Alerting:** `NetOpsValidationFailure` (2 m), `NetOpsConfigDrift` (2 m), `NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`.

## gNMI (sonic-vm only, report only)

gNMI does not exist on sonic-vs. These numbers come from one standalone sonic-vm probe node and are not SLOs: no long-running collector, scrape job or alert exists for gNMI yet.

- **SLI source:** `netops telemetry probe` gate bundle `probe-gnmi-2026-11-29/bundles/20261129T080013Z-2853a961fb31`.
- **Baseline:** `sync_response` 0.06 s after subscribe; real update 0.43 s after `config interface shutdown`; reconnect and resync 5.5 s after a gNMI server restart; one SAMPLE gap of 5.0 s at a 2 s interval during a flap (`bundles/20261129T075057Z-…`).
- **If promoted to SLOs later (proposed, unmeasured as objectives):** resync ≤ 15 s after server restart; SAMPLE gap ≤ 3 intervals. Preconditions: a supervised collector, a Prometheus job, and a staleness alert.

## Error-budget policy

1. **Invariant violated (I1 to I7, N4 outside maintenance):** stop approving and executing changes; open an investigation; resume only when the cause is understood and, where possible, a test reproduces it.
2. **Timing budget burned (T1, T2 over a day):** changes may continue only if `netops lab health` and `netops validate` (which read devices directly) pass; fix telemetry before the next change window.
3. **Drill-measured SLO missed (T3 to T5, N1 to N3):** repeat the drill once on a quiet host (`make doctor`). Two misses → regression; record it in `docs/progress.md` and review the related ADR (0010, 0015, 0016).
4. Targets are revised only with new evidence bundles cited here. Tightening needs at least five runs; loosening needs an ADR note.

## Alert coverage of the SLOs

| SLO | Covered by | Gap |
|---|---|---|
| I3 | `NetOpsRecoveryRequired`, `NetOpsJobStuck` | none |
| I6 | none | no rule on `netops_job_store_up` or worker heartbeat |
| T1, T4 | `NetOpsTelemetryStale`, `NetOpsExporterDown`, `NetOpsCollectionErrors` | Prometheus itself has no external watchdog |
| T5 | none | no rule on incident age or webhook rejections |
| N1 to N4 | `NetOpsBgpNeighborDown`, `NetOpsInterfaceDownUnexpected`, `NetOpsConfigDrift`, `NetOpsValidationFailure`, `NetOpsSonicServiceDown`, `NetOpsDeviceUnreachable` | none for negotiated hold time as a metric |
| G1 | none | no gNMI rules |

Performance and scale tests under `tests/perf/` are in progress in a separate work stream; their results are not used as baselines here.
