# NetOps360 — project instructions

Lab-bounded automation, validation, telemetry and controlled-remediation platform for a small **community SONiC** leaf-spine fabric on Containerlab (`sonic-vs` primary, `sonic-vm` fallback only). Full spec: `docs/project_spec.md` (authoritative). This file holds only durable rules.

## Session start
Read: this file → `docs/implementation_status.md` → `docs/progress.md` → newest files in `adr/` → `git status`.
Before compaction or at a milestone end, update `docs/progress.md` with: current slice, completed work, test results, blockers, next smallest step, uncommitted work.

## Non-goals
No other NOS. No Kubernetes, service mesh, multi-tenant SaaS, or distributed workflow engine. No EVPN/VXLAN/MPLS/SR/BFD before MVP. No claims about ASIC, line-rate, QoS/PFC/ECN, optics or platform telemetry from virtual results.

## Lab host
All network devices run on **this server** (EVE-NG host, 4 cores / 31 GiB). See ADR-0002. Check host load before bring-up, because EVE-NG labs share the CPU and kernel.

## Safety (hard rules)
- Ask first for: sudo, package installs, image pulls, Docker/Containerlab mutation, Docker daemon config, host network/firewall changes, privileged containers, push/PR/remote creation, publishing, fault injection.
- Never use `git reset --hard`, force-push, mass deletion, `docker system prune`, or broad cleanup. `make clean` removes project-owned resources only.
- Never use `--dangerously-skip-permissions`.
- Never write directly to APPL_DB/STATE_DB/ASIC_DB/COUNTERS_DB. Redis is read-only for diagnostics.
- Exactly one BGP config owner per device (ADR on BGP ownership). A full `config reload` is disruptive and is not a rollback.
- No secrets in Git, logs, evidence, or command lines. `.env.example` holds names only.
- Do not invent commands, image tags, YANG/Redis paths or outputs. Mark them UNVERIFIED/BLOCKED and cite sources in `docs/research_sources.md`.
- Mocks live only in clearly named unit-test fixtures. Live tests skip explicitly when the lab is absent. They never fall back to mocks.

## Architecture invariants
- **Single source of truth:** `intent/` (fabric.yml, policies.yml, telemetry.yml, environments/). Everything under `artifacts/generated/` is derived, deterministic and hash-manifested. Never hand-edit it.
- Plan → immutable approval (bound to git SHA, intent digest, artifact digest, targets, diff digest, precheck digest, expiry) → revalidate → per-device fenced lock → apply → verify postconditions → evidence.
- Fail closed on unknown capability, missing backup, stale telemetry, failed precheck, lock loss.
- Never change both members of a redundant pair at once.
- Collection/telemetry paths are read-only. Uncertain writes become RECOVERY_REQUIRED and are never blindly retried.
- Every live run writes an evidence bundle, tagged with the platform (sonic-vs / sonic-vm / mock / hardware).

## Commands
Toolchain: uv-managed Python (see ADR-0004). Make targets are the interface. They are filled in as slices land, so use `make help` to see which are implemented.
`make doctor | setup | lint | format | typecheck | test | test-unit | test-contract | intent-validate | generate | lab-up-minimal | lab-up | lab-status | lab-health | lab-down | validate | evidence-verify | telemetry-up | telemetry-down | telemetry-status | scenario`
Change pipeline: `netops plan | approve | execute | jobs show`, API `make api-up`, worker `make worker-up`. Incidents: `netops incidents list|show`, `netops remediation plan|approve|execute`. gNMI (sonic-vm only): `make pki-init gnmi-capabilities gnmi-probe`. Supply chain: `make ci-local sbom audit workflow-lint telemetry-check`.
Operator tools: `netops locks list`, `netops incidents ack|close --reason`, `netops api token list|revoke`, `netops recovery resolve <job>` (validates devices first; otherwise `--force --reason`, audited), `netops lab redeploy-node` / `make lab-redeploy-node` (the dead-node path). Make defaults: `LAB_ENV ?= full`, `PROFILE ?= lab`; `make validate` and `make lab-down` require an explicit `LAB_ENV`.
Live commands need docker access. Faults are disabled unless `NETOPS360_ALLOW_FAULTS=1` or `--i-understand-this-is-disruptive` is given (`netops scenario list|run`, `netops lab validate --with-faults`). Never run faults in CI.

## CLI exit codes
0 ok · 1 validation violations · 2 usage · 3 generated drift (`--check`) · 4 fail-closed precondition (unready/stale/unauthorized fault) · 5 RECOVERY_REQUIRED.

## Code
`src/netops360/` typed Python (Ruff, mypy, pytest, Pydantic, Typer). Subprocess calls use argument lists, never `shell=True` with interpolation. Inject transports, clock, stores and locks. UTC for persisted times, monotonic clocks for durations. Retries only for safe reads.
pytest markers: unit, contract, offline, integration, change, failure, e2e, slow, requires_lab, requires_gnmi.

## Where things are
Status: `docs/implementation_status.md`, `docs/traceability.md`. Decisions: `adr/`. Environment and versions: `docs/environment.md`, `docs/compatibility_matrix.md`. Status words: NOT_STARTED, IN_PROGRESS, IMPLEMENTED, TESTED_OFFLINE, TESTED_LIVE_VS, TESTED_LIVE_VM, TESTED_HARDWARE, BLOCKED, DEFERRED. Implemented is not the same as tested.

## Subagent routing
Research/doc verification → Fable. Coding → Opus at high effort.
