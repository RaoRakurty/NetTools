# Progress log

Newest entry first. Each entry covers: current slice, completed work, test results, blockers, next smallest step, uncommitted work.

## 2026-11-29 (later) — Slices A and B done; C and E in progress

- **Completed and verified independently:**
  - **Slice A (TESTED_OFFLINE):** lockfile install, lint and strict mypy clean, 117 unit tests (now 205), deterministic generation.
  - **Slice B (TESTED_LIVE_VS):** real SONiC 202511/1290417 on every switch; interface mapping; 4 BGP views; host1↔host2 ping; bypass negative proof; evidence bundles verify.
  - Committed locally as `7c1dd35` on `feat/netops360-foundation` (not pushed).
- **Key findings** (ADR-0007/0008):
  - No bgpcfgd/frrcfgd in docker-sonic-vs, so netops360 is the FRR-native single writer.
  - The image's `switch_type=switch` breaks GCU until normalized via `apply-patch -i`.
  - `docker restart` kills a node.
  - Readiness gate plus postcondition verification is mandatory.
- **Full fabric:** first bring-up passed 47/47 (12 BGP views, all host pairs).
- **In progress:** Slice C (ASIC_DB ECMP check, fault-scenario framework, measured uplink failure, full-env bypass) and Slice E (exporter, compose stack, alerts, dashboards), each with a dedicated agent and no overlapping files.
- **Next smallest step:** verify C and E, commit, then Slice D (plan/approval/jobs/API) per ADR-0011..0013.
- **Uncommitted:** docs updates since `7c1dd35`, plus C/E work in progress.

## 2026-11-29 — Slice 0 (discovery)

- **Current slice:** 0, discovery and project scaffolding docs.
- **Completed:** read-only host/repo discovery (`docs/environment.md`); spec saved (`docs/project_spec.md`); `CLAUDE.md`; status, traceability and progress docs; initial ADRs 0001–0005; upstream research delegated (results go to `docs/research_sources.md`, `docs/compatibility_matrix.md`).
- **User directives:** build all network devices on this server (EVE-NG host). Subagent routing: Fable for research, Opus at high effort for coding.
- **Tests:** none yet (no code).
- **Blockers:** ENV-1..ENV-5 in `docs/implementation_status.md`. Docker, Containerlab, uv and SONiC images are all absent, and sudo needs a password.
- **Next smallest step:** with approval, install `uv` user-locally → Slice A (pyproject, lockfile, intent schema, offline tests).
- **Uncommitted:** all files from this session (nothing committed; committing needs the user's go-ahead).
