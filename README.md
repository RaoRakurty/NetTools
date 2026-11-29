# NetOps360

**Network automation, validation, telemetry and controlled remediation for a community-SONiC leaf-spine fabric.** It's a lab-sized system built with production engineering habits.

- **Real community SONiC** (202511, build 1290417) on Containerlab: 2 spines, 3 leaves, 3 Linux hosts, IPv4 eBGP with ECMP.
- **One source of truth:** `intent/` YAML → validated Pydantic model → deterministic, hash-manifested artifacts (topology, CONFIG_DB, FRR, inventory, test expectations, telemetry targets).
- **Safe change pipeline:**
  - **Plans:** immutable plans bound to a digest, single-use approvals, stale-plan rejection.
  - **Execution:** durable jobs with fenced device locks, a canary first, then redundancy-aware batches.
  - **Rollback and recovery:** GCU checkpoint/rollback, and RECOVERY_REQUIRED instead of blind retries.
- **Evidence for every live run:** hash-verified bundles (`netops evidence verify`).
- **Observability:** polling exporter → Prometheus → Grafana (5 dashboards) → Alertmanager. gNMI streaming over mutual TLS on sonic-vm.
- **Incidents:** alert ingestion with dedup and replay safety → incidents → read-only diagnosis → allowlisted remediation through the same approval pipeline.
- **CI/CD:** least-privilege GitHub Actions pinned by SHA, SBOM, pip-audit, gitleaks, CodeQL, and a separate trust domain for live-lab runs.

> **Honest scope.** Everything runs on virtual switches (docker-sonic-vs / sonic-vm). Results say nothing about ASIC hashing, line rate, buffers/QoS, optics or platform sensors. See [docs/topology.md](docs/topology.md) Layer 5.

## What's been proven (live)

| Capability | Evidence |
|---|---|
| Fabric up, 12 BGP views, ECMP in FRR/kernel/APPL_DB/ASIC_DB | `artifacts/evidence/milestones/slice-c/` |
| Management-bypass negative proof (cut uplinks → pings fail) | `milestones/slice-b/`, `slice-c/` |
| Uplink failure: far-side detection 125–165 s → **8–10 s** after intent-driven BGP timers (ADR-0015) | `milestones/slice-c/`, `slice-c-timers/` |
| Plan → approve → canary → batch deploy; stale/replay rejection; rollback; RECOVERY_REQUIRED | `milestones/slice-d/` |
| Telemetry, stale-data alerting, live BGP-down alerts | Slice E (ADR-0010) |
| gNMI: Capabilities, ON_CHANGE + SAMPLE, sync, real update in 0.43 s, reconnect; mTLS | `artifacts/evidence/probe-gnmi-2026-11-29/` |
| Config drift → alert → incident → approved remediation → closed in ~3–3.6 min; link failure escalated, not "fixed" | `milestones/slice-g/` |

Status per slice: [docs/implementation_status.md](docs/implementation_status.md). Requirement-to-evidence map: [docs/traceability.md](docs/traceability.md).

## Quick start

Prerequisites: Linux x86_64 with Docker, Containerlab ≥ 0.83, and `uv` ([docs/environment.md](docs/environment.md) has the exact versions). Docker group membership is root-equivalent; see the threat model.

```bash
make setup            # uv sync --locked (Python 3.12, pinned deps)
make ci-local         # lint, mypy, unit/contract/offline tests, generate --check, audit, SBOM
make intent-validate  # validate both environments
make generate         # deterministic artifacts under artifacts/generated/<env>/

# Lab (needs the pinned SONiC image loaded as docker-sonic-vs:202511; see ADR-0006)
make lab-up           # full fabric: deploy + bootstrap to intent (writes evidence)
make validate LAB_ENV=full
make telemetry-up     # Prometheus/Alertmanager/Grafana (127.0.0.1) + exporter
make demo             # guided walkthrough (non-disruptive by default)
```

Grafana on a remote lab host: `ssh -N -L 3000:127.0.0.1:3000 <user>@<lab-host>`, then open http://localhost:3000.

Disruptive actions (fault scenarios, bypass tests, live drills) refuse to run without `NETOPS360_ALLOW_FAULTS=1` or `--i-understand-this-is-disruptive`, and never run in CI.

## Repository map

| Path | What |
|---|---|
| `intent/` | The only hand-authored network state |
| `src/netops360/` | Python package (see [docs/architecture.md](docs/architecture.md) §7) |
| `artifacts/generated/` | Derived artifacts (never edit) |
| `artifacts/evidence/milestones/` | Curated, hash-verified proof per slice |
| `scenarios/` | Declarative, authorization-gated fault scenarios |
| `ansible/` | Orchestration playbooks (controller-side module calling the package) |
| `telemetry/`, `grafana/`, `compose.yml` | Monitoring stack, alert rules, dashboards |
| `adr/` | Architecture decisions, with evidence and revisit triggers |
| `runbooks/` | Operational runbooks |
| `docs/` | Spec, topology and architecture guides, threat model, SLOs, demo, research sources |

## Learning path (training / interviews)

1. [docs/topology.md](docs/topology.md): the network, layer by layer, with an interview cheat sheet.
2. [docs/architecture.md](docs/architecture.md): how a change travels from Git to a switch safely.
3. ADRs [0007](adr/0007-bgp-config-ownership.md), [0008](adr/0008-config-apply-rollback-semantics.md), [0015](adr/0015-bgp-timers.md): three real problems found on the image and how they were solved:
   - no BGP config daemon in the image;
   - the image's own YANG rejecting its default config;
   - the hold-timer blackhole.
4. [docs/cicd.md](docs/cicd.md): Git, GitHub, pull requests, CI/CD and how they chain together, with the first real runs.
5. [docs/threat_model.md](docs/threat_model.md), then [docs/demo.md](docs/demo.md).

## License

Apache-2.0 (placeholder; see `LICENSE`).
