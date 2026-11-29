# Requirements traceability

Requirement IDs come from `docs/project_spec.md`. Rows are added as slices start. A status reaches TESTED_* only when there is a linked test **and** an evidence artifact.

| ID | Requirement | Implementation | Tests | Evidence | Status | Limitation |
|---|---|---|---|---|---|---|
| ENV-01 | Environment discovered and recorded | `docs/environment.md` | — | discovery commands listed in doc | IMPLEMENTED | Re-verify via `make doctor` once it exists |
| RES-01 | Upstream facts cited with URL and date | `docs/research_sources.md` | — | — | IMPLEMENTED | Release-branch facts re-checked on image where marked Observed |
| INT-01 | Single canonical intent tree, Pydantic-validated | `intent/`, `src/netops360/domain/`, `inventory/loader.py` | `tests/unit/test_repo_intent.py` | `make intent-validate` | TESTED_OFFLINE | — |
| INT-02 | Schema rejects duplicates, overlaps, bad ASNs/prefixes, asymmetric links, mgmt leakage, unknown refs | `domain/validation.py`, `domain/derive.py` | `tests/unit/test_validation_negative.py` | pytest output | TESTED_OFFLINE | — |
| GEN-01 | Deterministic generation + SHA-256 manifest | `rendering/` | `tests/unit/test_generation.py` | `netops generate --check` | TESTED_OFFLINE | — |
| LAB-01 | Minimal fabric on real community sonic-vs | `lab/lifecycle.py`, `lab/bootstrap.py` | `tests/integration/test_live_minimal.py` | `milestones/slice-b/20261129T053334Z-*` (sonic-identity) | TESTED_LIVE_VS | Virtual switch |
| LAB-02 | Front-panel interface mapping confirmed on the image | `domain/ports.py` | live `interface-mapping` check | `milestones/slice-b/20261129T053334Z-*` | TESTED_LIVE_VS | 32 ports exist in CONFIG_DB and kernel; only linked ports appear in lanemap.ini |
| LAB-03 | eBGP established (minimal: 4 device-side neighbor views) | `rendering/frr.py`, `sonic/frr_config.py`, `sonic/apply.py` | live `bgp-established` | `milestones/slice-b/20261129T053334Z-*` | TESTED_LIVE_VS | — |
| LAB-04 | host1↔host2 data-plane reachability | `lab/host_client.py` | live `host-ping` | same | TESTED_LIVE_VS | — |
| LAB-05 | Management-bypass negative proof | `validation/suite.py` | live bypass test (uplink shut → 100% loss → restore) | same | TESTED_LIVE_VS | — |
| LAB-06 | Full fabric: 6 links / 12 neighbor views, ECMP in RIB+FIB | `validation/live.py` (`check_routes`, `ecmp-asic`), `sonic/parsers.py` | `tests/integration/test_live_full.py`, `tests/contract/test_asic_ecmp.py` | `milestones/slice-c/20261129T062121Z-*` | TESTED_LIVE_VS | Virtual ASIC: SAI programming only, no hashing claims |
| EVD-01 | Evidence bundle per live run + `netops evidence verify` | `evidence/bundle.py`, `evidence/redact.py` | `tests/unit/test_evidence.py` (tamper/missing/unlisted/unsafe) | every live bundle | TESTED_LIVE_VS | Unsigned (signing is stretch) |
| SAF-01 | `.claude/settings.json` guardrails | proposal in session report | — | — | IN_PROGRESS | Awaiting user review |
| CFG-01 | CONFIG_DB changes through a supported, validated mechanism (GCU) with postcondition verification | `sonic/configdb.py`, `sonic/apply.py` | unit + live bootstrap | `milestones/slice-b/20261129T053100Z-*` | TESTED_LIVE_VS | Requires bootstrap switch_type normalization (ADR-0008) |
| CFG-02 | Single BGP writer (FRR native); idempotent second apply | `sonic/frr_config.py` | unit differ tests + live no-op re-run | `milestones/slice-b/20261129T053255Z-*` | TESTED_LIVE_VS | FRR rollback is compensating, not transactional |
| SAF-02 | Fail closed on unready device | `lab/bootstrap.py` readiness gate | live | `milestones/slice-b/20261129T052750Z-*` | TESTED_LIVE_VS | — |
| LAB-07 | One uplink failure preserves connectivity (measured) | `scenarios/` uplink-failure | `test_live_full.py` (faults authorized) | `milestones/slice-c/20261129T0605*`, `0608*` | TESTED_LIVE_VS | Pre-ADR-0015: far side waits for the hold timer (125–165 s); re-measure after the timers deploy |
| LAB-08 | Full-env management-bypass negative proof | `scenarios/` fabric-isolation | `test_live_full.py` | `milestones/slice-c/20261129T061250Z-*` | TESTED_LIVE_VS | Shuts both uplinks one at a time (authorized fault) |
| FLT-01 | Fault injection: explicit authorization, restore in finally, RECOVERY_REQUIRED on failed restore, evidence | `scenarios/framework.py`, `scenarios/*.yml` | `tests/unit/test_scenarios.py` | scenario bundles | TESTED_LIVE_VS | Never run in CI |
| TEL-01 | Polling exporter with spec metric set, bounded labels, vanished-series handling | `telemetry/` | `tests/unit/test_telemetry_exporter.py`, `test_live_telemetry.py` | Prometheus query output (Slice E report) | TESTED_LIVE_VS | Interface counters from kernel netdev stats (no FLEX_COUNTER) |
| TEL-02 | Prometheus/Alertmanager/Grafana via compose, pinned, hardened, 127.0.0.1-bound | `compose.yml`, `telemetry/`, `grafana/` | `tests/unit/test_telemetry_stack.py`; promtool/amtool | `docker inspect` output | TESTED_LIVE_VS | Grafana admin password visible to the docker group (AR1) |
| TEL-03 | Stale telemetry shown honestly + alerted | rules `ExporterDown`, `TelemetryStale` | `promtool test rules` | stale drill timings | TESTED_LIVE_VS | — |
| BGP-01 | Fast failure detection via intent-declared BGP timers | `domain/models.py` BgpTimers, `rendering/frr.py`, `deployment/sessions.py` | `tests/unit/test_bgp_timers.py` | `milestones/slice-d/20261129T065544Z-*`, `milestones/slice-c-timers/` | TESTED_LIVE_VS | Spine detection 8.15–9.56 s (was 125–165 s) |
| CHG-01 | Immutable plan + digest + tamper detection | `planning/` | `tests/unit/test_planning*.py` | `milestones/slice-d/` | TESTED_LIVE_VS | — |
| CHG-02 | Approval bound to digest; replay/expiry/self-approval refused | `jobs/store.py`, `api/` | unit + failure tests | `milestones/slice-d/`, `slice-g/` | TESTED_LIVE_VS | Lab approvals are audit-flagged self-approvals |
| CHG-03 | Stale plan rejection (0 writes) | `deployment/executor.py` | failure + live | `milestones/slice-d/20261129T064851Z-*` | TESTED_LIVE_VS | — |
| CHG-04 | Canary first; failure blocks rest; redundancy-aware batches | `planning/builder.py`, `deployment/` | unit + live | `milestones/slice-d/20261129T064650Z-*` | TESTED_LIVE_VS | — |
| CHG-05 | No-op second apply | planner | live | `milestones/slice-d/20261129T065912Z-*`; Ansible changed=0 | TESTED_LIVE_VS | — |
| CHG-06 | Rollback validated; RECOVERY_REQUIRED on rollback failure | `deployment/` | failure + live | `milestones/slice-d/20261129T064954Z-*` | TESTED_LIVE_VS | FRR rollback compensating |
| JOB-01 | Durable jobs, leases, fencing, restart classification | `jobs/` | unit + SIGKILL test | `milestones/slice-g/20261129T080816Z-*` (fencing conflict) | TESTED_LIVE_VS | Single worker |
| API-01 | Scoped token auth, durable job creation, correlation IDs | `api/` | `tests/unit/test_api*.py` | live drills | TESTED_LIVE_VS | No OIDC (stretch) |
| ANS-01 | Ansible orchestration via controller-side module | `ansible/` | live `site.yml` changed=0 | Slice D report | TESTED_LIVE_VS | No native community-SONiC collection exists |
| INC-01 | Webhook auth/dedup/replay/out-of-order; durable lifecycle | `incidents/`, `api/` | unit + live | `milestones/slice-g/20261129T081032Z-*`, `082608Z-*` | TESTED_LIVE_VS | — |
| REM-01 | Diagnosis + allowlisted remediation via approval pipeline; escalate physical/unknown | `incidents/diagnosis.py`, `remediation/` | unit + live drills | `milestones/slice-g/` | TESTED_LIVE_VS | reset-bgp-session simulated only |
| GNMI-01 | gNMI Capabilities/paths/STREAM/sync/update/reconnect over mTLS | `telemetry/gnmi*.py`, `lab/pki.py`, `transports/ssh.py` | unit + live probe | `probe-gnmi-2026-11-29/bundles/20261129T080013Z-*` | TESTED_LIVE_VM | Standalone node; not yet a fabric member |
| CI-01 | Least-privilege, SHA-pinned CI; SBOM; audit; secret scan | `.github/`, `scripts/ci/` | `tests/unit/test_ci_policy.py` | local runs | TESTED_OFFLINE | Never run on GitHub |
