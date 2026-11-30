# Implementation status

Last updated: 2026-11-30. Status words are defined in `CLAUDE.md`.

## Overall: MVP complete (v0.2.0)
Every slice in `docs/project_spec.md` is implemented and tested at the level shown below. Final regression on `main` (2026-11-30): `lab validate` 50/50 (`artifacts/evidence/20261130T012614Z-f1bc7145b66b`); live pytest 21 passed, 3 skipped (fault tests, which need an explicit `NETOPS360_ALLOW_FAULTS=1`); 1030 offline tests; CI green on GitHub; live-lab runs from GitHub on the lab host.

Open by design, not unfinished work:
- self-approval (single engineer, audit-flagged);
- `reset-bgp-session` live drill (ADR-0016: not reproducible without a contrived fault);
- API TLS (F6) and SSH host-key pinning before bootstrap (F15): ACCEPTED-RISK on this host-local lab;
- the license choice (`LICENSE` is an Apache-2.0 placeholder).


| Slice | Scope | Status | Gate evidence | Blockers |
|---|---|---|---|---|
| 0 | Discovery, spec, docs, initial ADRs | IMPLEMENTED | `docs/environment.md`, `docs/research_sources.md`, `docs/compatibility_matrix.md`, ADR-0001..0008 | — |
| A | Foundation / offline intent | TESTED_OFFLINE | `uv sync --locked`; lint/mypy clean; 117 unit tests; `netops generate --env all --check` up to date | — |
| B | Minimal SONiC fabric | TESTED_LIVE_VS | `artifacts/evidence/milestones/slice-b/` (31/31 live checks; idempotent re-run; bypass negative proof); 205 unit / 31 contract / 9 integration tests | — |
| C | Full fabric / ECMP | TESTED_LIVE_VS | `artifacts/evidence/milestones/slice-c/`: 50/50 non-disruptive incl. ASIC_DB ECMP; 96/96 with faults; measured uplink-failure + fabric-isolation | Hold-timer blackhole finding → ADR-0015 timers (deploying via Slice D) |
| D | Plan / apply / validate | TESTED_LIVE_VS | `milestones/slice-d/`: immutable plan + tamper detection, stale rejection (0 writes), replay/expiry/self-approval refusals, canary failure → rollback (others 0 writes), API+worker deploy of ADR-0015 timers (191/191), no-op re-plan, RECOVERY_REQUIRED drill; Ansible `site.yml` changed=0 | Approvals are audit-flagged self-approvals (single engineer) |
| E | Observability | TESTED_LIVE_VS | Exporter → Prometheus (4 targets UP) → Grafana (5 provisioned dashboards); stale drill: ExporterDown +36 s, TelemetryStale +81 s, resolved 9 s after restart; BGP-down alert fired during the Slice C scenario | — |
| F | gNMI streaming | TESTED_LIVE_VM | Standalone probe (`probe-gnmi-2026-11-29/`) **and** in-fabric: `full-gnmi` env with leaf3 as sonic-vm. Clean bootstrap 4m10s; validation 50/50; 12/12 BGP hold 9 s; mTLS (plaintext and no-client-cert refused); probe sync 0.06 s, update 0.49 s, reconnect 5.43 s; gnmic → Prometheus with recording rules, alerts and panels; no-op change via the worker over SSH; leaf3/spine2 uplink failure: worst loss 8.06 s. `milestones/slice-f-fabric/` | bgpcfgd restarts with the bgp container and re-adds 2 lines of drift (detected; bootstrap repairs). `lab redeploy-node` for sonic-vm (forget host key, SSH rekey, bootstrap, gNMI mTLS re-install, validate; ADR-0008 addendum 2026-11-30): TESTED_LIVE_VM (leaf3 recreated and back to 50/50 in 254 s, gNMI mTLS restored; a first attempt found a readiness gap, fixed) |
| G | Incidents / remediation | TESTED_LIVE_VS | `milestones/slice-g/`: webhook dedup/replay/out-of-order, restart durability, digest-bound approval, replay rejection, fencing conflict, CONFIG_DRIFT auto-diagnosed → approved remediation → RESOLVED/CLOSED in ~3–3.6 min; LINK_FAILURE escalated with no writes | reset-bgp-session tested on the simulated fabric only |
| SR | Security review hardening (F1–F19, 2026-11-29) | TESTED_OFFLINE + live no-op | F1 exception classification + worker survival, F2 per-device approved-diff binding, F3 DB-pinned self-approval policy + OS-uid CLI identity, F5 pre-auth throttle + bounded authn audit, F6–F17/F19 code fixes (see `docs/threat_model.md` finding map). Offline: 951 unit + 47 contract. Live (`full-gnmi`): `lab validate` 50/50 (`artifacts/evidence/20261129T120032Z-ac11d5bbc9f0`); API restarted on the new code (anonymous `/ready` → `{"ready": true}`); no-op change plan → execute → worker SUCCEEDED, 0 writes, manifest SHA recorded and cross-checked (`artifacts/evidence/20261129T120204Z-bb48ca344c96430299c425d001002569`) | F2 binding exercised live by real changes (hold timer 9→12→9 s, jobs 28b7180c and 1bcaed17, `milestones/f2-timer-change/`); F1 failure paths offline only; F4/F6-TLS/F15/F18 need user action (threat model); compose limits/gid apply at the next `make telemetry-up` |
| H | CI / supply chain | TESTED_OFFLINE | Policy test (33), actionlint+shellcheck, zizmor (0 findings), pip-audit (0 vulns), gitleaks history clean, promtool/amtool in pinned images, CycloneDX SBOM; all actions pinned by SHA | ci.yml, codeql.yml and release.yml run green on GitHub (PRs #1, #3, #4; v0.1.0 with SLSA provenance). live-lab.yml ran on the lab host (run 46293664522, `full-gnmi`, owner-approved, ephemeral runner): 50/50 live checks, live pytest 17 passed / 7 skipped, evidence verified |

## Environment blockers (detail)

| ID | Blocker | Needs | Status |
|---|---|---|---|
| ENV-1 | No pip/venv/uv | uv 0.13.10 user-local + CPython 3.12.16 | RESOLVED 2026-11-29 |
| ENV-2 | Docker missing | Docker 29.10.1 + Compose v5.8.1, daemon.json reviewed for EVE-NG | RESOLVED 2026-11-29 |
| ENV-3 | Containerlab missing | 0.83.0 from checksum-verified .deb | RESOLVED 2026-11-29 |
| ENV-4 | No SONiC image | docker-sonic-vs 202511 build 1290417 loaded | RESOLVED 2026-11-29 |
| ENV-5 | rao not in docker group | Added to docker + clab_admins (user-authorized) | RESOLVED 2026-11-29 |
