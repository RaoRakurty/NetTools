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
| LAB-06 | Full fabric: 6 links / 12 neighbor views, ECMP in RIB+FIB | — | — | — | NOT_STARTED | VS cannot show ASIC ECMP hashing |
| EVD-01 | Evidence bundle per live run + `netops evidence verify` | `evidence/bundle.py`, `evidence/redact.py` | `tests/unit/test_evidence.py` (tamper/missing/unlisted/unsafe) | every live bundle | TESTED_LIVE_VS | Unsigned (signing is stretch) |
| SAF-01 | `.claude/settings.json` guardrails | proposal in session report | — | — | IN_PROGRESS | Awaiting user review |
| CFG-01 | CONFIG_DB changes through a supported, validated mechanism (GCU) with postcondition verification | `sonic/configdb.py`, `sonic/apply.py` | unit + live bootstrap | `milestones/slice-b/20261129T053100Z-*` | TESTED_LIVE_VS | Requires bootstrap switch_type normalization (ADR-0008) |
| CFG-02 | Single BGP writer (FRR native); idempotent second apply | `sonic/frr_config.py` | unit differ tests + live no-op re-run | `milestones/slice-b/20261129T053255Z-*` | TESTED_LIVE_VS | FRR rollback is compensating, not transactional |
| SAF-02 | Fail closed on unready device | `lab/bootstrap.py` readiness gate | live | `milestones/slice-b/20261129T052750Z-*` | TESTED_LIVE_VS | — |
