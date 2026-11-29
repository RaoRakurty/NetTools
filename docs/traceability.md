# Requirements traceability

Requirement IDs come from `docs/project_spec.md`. Rows are added as slices start. A status reaches TESTED_* only when there is a linked test **and** an evidence artifact.

| ID | Requirement | Implementation | Tests | Evidence | Status | Limitation |
|---|---|---|---|---|---|---|
| ENV-01 | Environment discovered and recorded | `docs/environment.md` | — | discovery commands listed in doc | IMPLEMENTED | Re-verify via `make doctor` once it exists |
| RES-01 | Upstream facts cited with URL and date | `docs/research_sources.md` | — | — | IMPLEMENTED | Release-branch facts re-checked on image where marked Observed |
| INT-01 | Single canonical intent tree, Pydantic-validated | `intent/`, `src/netops360/domain/`, `inventory/loader.py` | `tests/unit/test_repo_intent.py` | `make intent-validate` | TESTED_OFFLINE | — |
| INT-02 | Schema rejects duplicates, overlaps, bad ASNs/prefixes, asymmetric links, mgmt leakage, unknown refs | `domain/validation.py`, `domain/derive.py` | `tests/unit/test_validation_negative.py` | pytest output | TESTED_OFFLINE | — |
| GEN-01 | Deterministic generation + SHA-256 manifest | `rendering/` | `tests/unit/test_generation.py` | `netops generate --check` | TESTED_OFFLINE | — |
| LAB-01 | Minimal fabric on real community sonic-vs | — | — | — | IN_PROGRESS | — |
| LAB-02 | Front-panel interface mapping confirmed on the image | `domain/ports.py` | (Slice B live test) | `probe-2026-11-29/facts-sa.txt`, `cli.txt` | IN_PROGRESS | Observed on probe; full-lab test pending |
| LAB-03 | eBGP established (minimal: 4 device-side neighbor views) | — | — | — | BLOCKED | — |
| LAB-04 | host1↔host2 data-plane reachability | — | — | — | BLOCKED | — |
| LAB-05 | Management-bypass negative proof | — | — | — | BLOCKED | — |
| LAB-06 | Full fabric: 6 links / 12 neighbor views, ECMP in RIB+FIB | — | — | — | NOT_STARTED | VS cannot show ASIC ECMP hashing |
| EVD-01 | Evidence bundle per live run + `netops evidence verify` | — | — | — | NOT_STARTED | — |
| SAF-01 | `.claude/settings.json` guardrails | proposal in session report | — | — | IN_PROGRESS | Awaiting user review |
