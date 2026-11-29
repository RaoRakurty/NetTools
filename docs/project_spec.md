<!--
Canonical full specification for NetOps360, saved verbatim from the kickoff prompt on 2026-11-29.
Only change from the original: a markdown separator row was added to the "Fabric links" table so it renders.
CLAUDE.md is the concise derivative; this file is the authority when they disagree.
-->

# NetOps360 — Production-Grade Claude Code Master Prompt

## Mission

You are the lead engineer responsible for building NetOps360, a production-inspired but lab-bounded network automation, validation, telemetry, observability, and controlled-remediation platform for a small SONiC leaf-spine fabric.

The project must use community SONiC only for all leaf and spine switches. The primary virtual platform is Containerlab sonic-vs; Containerlab sonic-vm is an allowed fallback when required by image compatibility or missing capabilities. Do not substitute another network operating system.

The project is intended to teach and demonstrate strong engineering practice across Python automation, Ansible orchestration, Network as Code, validation frameworks, telemetry, observability, APIs, CI/CD, operational safety, and SONiC internals. It is not permission to claim production-readiness on physical switching ASICs, line-rate performance, hardware-specific QoS, PFC/ECN, optics, thermal/platform telemetry, or vendor ASIC behavior unless those capabilities are actually tested on real hardware.

Build the project as an individual-engineer-sized system. Prefer a modular monolith and a small number of well-defined processes over microservices. Optimize for correctness, reproducibility, traceability, observability, and safe failure modes rather than feature count.

## Non-negotiable operating rules

1. Inspect first, then act. Before creating or modifying anything, inspect the repository, git state, host OS, architecture, Python, Docker, Containerlab, available memory/disk, and any existing SONiC images.

2. Use official primary sources for capability claims. Verify SONiC, Containerlab, FRR, gNMI/OpenConfig, Ansible, Prometheus, Grafana, GitHub Actions, pytest, and Claude Code behavior against current upstream documentation or source repositories. Record source URLs and retrieval date in docs/research_sources.md.

3. Do not invent commands, paths, modules, image tags, YANG paths, Redis schemas, or successful outputs. If a capability cannot be verified, mark it UNVERIFIED or BLOCKED.

4. Do not silently simulate live-device success. Mock/synthetic data is allowed only in explicitly named unit-test fixtures and offline demos. Never present mocked tests as integration tests.

5. Do not change host networking, install privileged system packages, pull large images, start privileged containers, use sudo, alter firewall rules, modify Docker daemon configuration, create remote repositories, push commits, create PRs, publish artifacts, or run destructive/fault-injection actions without explicit user approval.

6. Never use --dangerously-skip-permissions for this project. Use Claude Code permissions and hooks for deterministic guardrails. Create .claude/settings.json only after showing the intended permission policy to the user; use deny rules for destructive commands and protected files.

7. Keep changes reversible. Before modifying an existing file, understand its purpose and preserve unrelated user work. Never use git reset --hard, force-push, mass deletion, or broad cleanup commands as shortcuts.

8. No hidden source-of-truth duplication. Human-authored intended network state must have one canonical schema and one canonical intent tree. Everything else—Ansible inventory, rendered SONiC config, validation expectations, telemetry target files, topology fragments—must be generated or derived.

9. No automatic remediation by default. The platform may detect, diagnose, plan, and simulate remediation automatically; execution of a configuration-changing remediation requires a human approval bound to an immutable plan unless the action is explicitly allowlisted as a lab-safe reversible operation.

10. Treat every write as potentially partial. A command returning success does not prove all intended network state converged. Verify postconditions after each write.

11. Preserve evidence. Every real deployment, validation, fault injection, rollback, or remediation run must produce an evidence bundle with timestamps, git revision, intent digest, target devices, commands/API operations invoked, pre/post snapshots, results, and limitations.

12. Stop at genuine blockers. If a required external prerequisite or privileged action is unavailable, implement everything that can be verified locally, document the blocker precisely, and do not claim the blocked criterion is complete.

## Scope and non-goals

### In scope

- Community SONiC leaf/spine switches only.
- Containerlab sonic-vs primary, sonic-vm optional fallback.
- Two-spine / three-leaf full fabric and one-spine / two-leaf minimal fabric.
- IPv4 eBGP underlay, ECMP where demonstrably supported, host subnet reachability.
- Git-managed intended state using YAML, Pydantic, and Jinja2.
- Read-only inspection of SONiC operational Redis databases.
- Supported SONiC configuration mechanisms selected only after image capability discovery.
- Python automation package, typed CLI, transports, validation, telemetry collectors, API, and durable job state.
- Ansible orchestration for prechecks, backups, plans, staged deployment, postchecks, and rollback coordination.
- pytest offline/live/change-validation suites.
- Real gNMI capability discovery and at least one real streaming subscription if the chosen image supports it.
- Prometheus, Grafana, Alertmanager, alert ingestion, incident state, remediation planning, and controlled execution.
- GitHub Actions for safe offline CI; live lab workflows only on an isolated approved runner.
- Threat model, ADRs, runbooks, SLOs/SLIs, evidence, provenance, SBOM/scanning, and recovery procedures.

### Explicit non-goals for MVP

- Multi-tenant SaaS.
- Kubernetes.
- Service mesh.
- Distributed workflow engine.
- Multi-region HA control plane.
- Physical ASIC validation.
- Line-rate throughput benchmarking.
- Hardware-specific buffer, QoS, PFC, ECN, optics, fans, PSU, or thermal guarantees.
- EVPN/VXLAN, RoCE, MPLS, Segment Routing, BFD, or advanced policy until the base project is complete.
- Direct writes to ASIC_DB, APPL_DB, STATE_DB, COUNTERS_DB, or Redis as an unsupported configuration mechanism.
- Trusting Enterprise SONiC Ansible collections to work with community SONiC without verification.

## Delivery levels

Build in three levels so the project remains achievable.

### MVP

A reproducible SONiC lab; canonical intent; deterministic config generation; Python collection; safe plan/diff/deploy workflow; offline/live validation; polling exporter; Prometheus/Grafana/Alertmanager; FastAPI job/approval model; basic CI; documented fault injection; evidence bundles.

### Hardening

Real gNMI streaming; TLS where supported; durable worker/lease model; immutable approvals; canary deployment; rollback/recovery state machine; alert replay protection; richer drift detection; SBOM/provenance/scanning; SLO dashboards; performance/failure tests.

### Stretch

Additional SONiC YANG/OpenConfig operations, signed release artifacts, external identity provider/OIDC, Postgres-backed durable jobs, distributed locks, broader scale tests, optional physical SONiC hardware validation.

Do not begin stretch items while MVP gates are failing.

## Initial research and environment discovery

Before implementation, create docs/research_sources.md and docs/environment.md.

Inspect:

- pwd, repository contents, git branch/status/remotes.
- OS distribution/version and kernel.
- CPU architecture and virtualization support.
- CPU count, RAM, disk free space.
- Python and package manager availability.
- Docker engine/client and Compose plugin.
- Containerlab version.
- Existing SONiC images and their digests.
- Existing Docker networks and route overlaps.
- Port conflicts for API, Prometheus, Grafana, Alertmanager, exporter, and gNMI.

Research and record current upstream facts before choosing versions:

- SONiC release/build branch and exact image artifact source.
- Containerlab compatibility for sonic-vs and sonic-vm.
- sonic-vs front-panel interface mapping for the chosen image.
- SONiC routing configuration mode and BGP ownership model.
- Supported incremental configuration/patch mechanisms.
- gNMI server availability, authentication, encodings, models, and paths.
- FRR version and multipath behavior in the selected SONiC build.
- Any relevant known virtual-switch limitations.

Create docs/compatibility_matrix.md with columns:

- component
- selected version/build
- source/revision
- image digest or package hash when available
- verified capabilities
- unverified capabilities
- known limitations
- evidence command
- last verified date

Do not hardcode a “latest” version in code. Pin the exact tested version/digest after discovery.

## Architecture principles

1. Canonical intent, derived artifacts. Use a single authoritative intent tree under intent/. Do not maintain overlapping hand-authored devices.yml, links.yml, bgp.yml, and generated inventories that can drift from one another.

2. Plan before apply. Every change must produce a deterministic plan before execution.

3. Approval binds to immutable content. Approval is valid only for a plan identified by: git commit, intent digest, rendered artifact digest, target set, diff digest, precheck result digest, and expiry time.

4. Revalidate immediately before apply. If current state, git revision, intent, target membership, or preconditions changed after approval, invalidate the plan.

5. Per-device fencing. Writes require a device-scoped lock/lease with a unique fencing token; stale workers must not be able to continue a write after lease loss.

6. Redundancy awareness. Do not make potentially disruptive changes to both members of a redundant pair simultaneously.

7. Read/write separation. Collection and telemetry paths must be read-only. Configuration paths must be explicit, separately authorized, and auditable.

8. Fail closed. Unknown capability, missing backup, stale telemetry, failed precheck, lock loss, or validation uncertainty blocks automatic writes.

9. Desired configuration is not operational health. Drift, protocol failure, link failure, and telemetry loss are distinct conditions and must have distinct diagnosis/remediation paths.

10. Virtual evidence is virtual evidence. Record whether each test ran on SONiC-VS, SONiC-VM, mock fixtures, or real hardware.

## Network topology

### Full topology

- spine1: SONiC, AS 65000
- spine2: SONiC, AS 65000
- leaf1: SONiC, AS 65001
- leaf2: SONiC, AS 65002
- leaf3: SONiC, AS 65003
- host1, host2, host3: Linux data-plane endpoints

Every leaf connects to both spines: six fabric links total. Each leaf connects to one Linux host: three host-facing links.

### Minimal topology

- spine1
- leaf1
- leaf2
- host1
- host2

### Management addressing

Use 172.30.100.0/24 only after collision checks:

- spine1 172.30.100.11
- spine2 172.30.100.12
- leaf1 172.30.100.21
- leaf2 172.30.100.22
- leaf3 172.30.100.23

### Loopbacks

- spine1 10.255.0.1/32
- spine2 10.255.0.2/32
- leaf1 10.255.0.11/32
- leaf2 10.255.0.12/32
- leaf3 10.255.0.13/32

### Fabric links

| Link | Prefix | Spine IP | Leaf IP |
|---|---|---|---|
| spine1-leaf1 | 10.0.0.0/31 | 10.0.0.0 | 10.0.0.1 |
| spine1-leaf2 | 10.0.0.2/31 | 10.0.0.2 | 10.0.0.3 |
| spine1-leaf3 | 10.0.0.4/31 | 10.0.0.4 | 10.0.0.5 |
| spine2-leaf1 | 10.0.0.6/31 | 10.0.0.6 | 10.0.0.7 |
| spine2-leaf2 | 10.0.0.8/31 | 10.0.0.8 | 10.0.0.9 |
| spine2-leaf3 | 10.0.0.10/31 | 10.0.0.10 | 10.0.0.11 |

### Host-facing networks

- leaf1 192.168.10.1/24, host1 192.168.10.10/24
- leaf2 192.168.20.1/24, host2 192.168.20.10/24
- leaf3 192.168.30.1/24, host3 192.168.30.10/24

Hosts must use the leaf as their default gateway or explicit routes appropriate to the test.

### Routing policy requirements

Use IPv4 eBGP on every leaf-spine link. Preserve the shared spine ASN 65000; document why two spines sharing an ASN still allow the leaves to learn equal paths when the advertised paths are otherwise equivalent. Verify actual FRR multipath behavior in the selected image rather than assuming it.

Implement explicit import/export policy. At minimum:

- Only advertise intended loopbacks, connected fabric reachability where needed, and host-facing prefixes.
- Prevent accidental management-network advertisement.
- Prevent unintended default-route or arbitrary connected-route leakage.
- Do not use allowas-in, as-override, or equivalent exceptions unless a demonstrated design requirement exists.
- Verify ECMP in both RIB and forwarding state where the virtual platform exposes meaningful forwarding evidence.

Do not claim hashing quality, ASIC ECMP group programming, or line-rate behavior from SONiC-VS.

### Management-bypass prevention

Data-plane validation must originate from host data interfaces/namespaces and destination host data IPs. The Linux host containers must not use the Docker management network as an alternate path for test traffic. Add a test that proves the path fails when the fabric is intentionally disconnected, to demonstrate that validation is not accidentally bypassing the SONiC data plane.

## SONiC-specific correctness requirements

Document and inspect, as supported by the selected image:

- CONFIG_DB
- APPL_DB
- STATE_DB
- ASIC_DB
- COUNTERS_DB
- Redis/database container
- FRRouting/BGP container
- SWSS and Orchagent
- syncd
- SAI and virtual-switch implementation
- SONiC CLI and sonic-cfggen
- YANG models and Management Framework
- gNMI/telemetry service

Maintain the conceptual distinction among:

- Git intended state
- generated candidate configuration
- running CONFIG_DB
- persisted startup configuration
- FRR effective/running state
- application/operational state
- forwarding-programming state
- measured data-plane behavior

Read-only Redis inspection is allowed for diagnostics and validation. Do not use direct Redis writes to operational databases as a configuration mechanism.

Before choosing a configuration method, detect the image's routing mode and supported update mechanism. Prefer a supported validated incremental mechanism when available. Treat a full config reload as disruptive and do not call it “rollback.” If generic config updater/checkpoint/rollback is available and verified on the selected image, use it for transactional candidate application where appropriate; otherwise implement staged compensating recovery and clearly describe the weaker semantics.

Do not mix multiple BGP ownership mechanisms. If the image uses ConfigDB/frrcfgd unified routing management, configure BGP through that model. If a different supported mode is selected, document it and ensure one writer owns BGP configuration.

After any change intended to persist across reboot, explicitly verify both running state and persisted startup state using the selected image's supported save/persistence workflow.

## Canonical intent model

Use:

intent/
├── fabric.yml
├── policies.yml
├── telemetry.yml
└── environments/
    ├── minimal.yml
    └── full.yml

fabric.yml must contain or reference all device/link/interface/addressing/BGP/role data required to derive the lab.

Pydantic models must reject:

- duplicate names
- duplicate management/data IPs
- overlapping non-intended subnets
- invalid prefixes
- invalid ASNs
- asymmetric or missing links
- impossible interface mappings
- duplicate front-panel port assignments
- management subnet leaked into routing advertisements
- BGP neighbor mismatches
- role/topology violations
- host gateway mismatches
- policy references to unknown objects
- telemetry targets not present in inventory

Derived outputs go under artifacts/generated/ and are never human-authored. Include a deterministic manifest containing SHA-256 hashes of every generated artifact.

## Repository structure

Create a structure similar to:

netops360/
├── README.md
├── CLAUDE.md
├── LICENSE
├── SECURITY.md
├── CONTRIBUTING.md
├── Makefile
├── pyproject.toml
├── uv.lock or equivalent lockfile
├── compose.yml
├── .env.example
├── .gitignore
├── .pre-commit-config.yaml
├── CODEOWNERS
├── intent/
├── schemas/
├── src/netops360/
│   ├── cli/
│   ├── domain/
│   ├── inventory/
│   ├── rendering/
│   ├── transports/
│   ├── sonic/
│   ├── collection/
│   ├── planning/
│   ├── deployment/
│   ├── validation/
│   ├── telemetry/
│   ├── incidents/
│   ├── remediation/
│   ├── jobs/
│   ├── api/
│   └── observability/
├── lab/
├── ansible/
├── tests/
├── telemetry/
├── grafana/
├── scenarios/
├── runbooks/
├── artifacts/
├── docs/
├── adr/
├── .claude/
└── .github/

Use a src/ package layout and install the package in editable mode for development. Use one Python dependency authority and a lockfile. Pin runtime and CI dependencies reproducibly.

## Architecture Decision Records

Create ADRs for material choices including:

- selected SONiC image/build and why
- sonic-vs vs sonic-vm decision
- canonical intent schema
- BGP configuration ownership method
- config apply/rollback semantics
- transport abstraction
- Ansible integration strategy
- telemetry collection modes
- job execution architecture
- approval-binding model
- API authentication
- persistence store
- CI runner trust boundary

Each ADR includes context, options, decision, consequences, verification evidence, and revisit triggers.

## Threat model and trust boundaries

Create docs/threat_model.md before enabling write paths.

Identify assets:

- network credentials
- gNMI certificates/keys
- API credentials
- GitHub tokens
- intended state
- backups
- approval records
- job database
- audit/evidence bundles
- Docker socket/daemon
- self-hosted runner

Identify actors and boundaries:

- local developer
- Claude Code process
- API caller
- GitHub-hosted CI
- self-hosted lab runner
- SONiC management plane
- monitoring stack
- Linux host test endpoints
- Docker daemon

Threats include:

- command injection
- template injection
- path traversal
- unsafe shell expansion
- malicious/untrusted PR content
- compromised dependency/action/image
- credential exfiltration
- Docker socket compromise
- overprivileged runner
- replayed approval
- stale approval
- TOCTOU between plan and apply
- duplicate/replayed alert webhook
- concurrent conflicting writes
- stale worker after lock expiry
- partial configuration success
- telemetry spoof/staleness
- data-plane bypass
- secret leakage in logs/artifacts/backups

Mitigations must be testable where possible.

## Secrets, identity, and TLS

- Never commit passwords, tokens, private keys, bearer tokens, API secrets, or unredacted backups.
- .env.example contains names only.
- Prefer short-lived credentials where practical.
- Store local secrets outside Git.
- Generate lab-only certificates through a documented local PKI script when TLS is supported.
- gNMI must use TLS unless the selected SONiC lab image demonstrably cannot.
- FastAPI sensitive endpoints require authentication and authorization.
- Read-only and write/admin API roles must be distinct.
- Never pass secrets on command lines when safer mechanisms exist.
- Redact secrets from structured logs, evidence, exceptions, and debug output.

## Python engineering standards

Use modern typed Python and a src/ package.

Requirements:

- Ruff
- mypy or pyright
- pytest
- Pydantic
- Typer
- httpx where needed
- structured JSON logging
- explicit exception hierarchy
- dependency injection for transports, clock, job store, locks, credential providers
- bounded retries with jitter for safe reads only
- no retry of ambiguous writes unless idempotency is proven
- monotonic clocks for durations
- UTC timestamps for persisted events
- correlation IDs
- subprocess argument arrays rather than interpolated shell strings
- validated device/interface/path inputs

Implement:

- DockerExecTransport
- SSHTransport
- MockTransport only for offline tests

A transport reports capabilities and identity.

## SONiC client and capability discovery

Build SonicClient around verified structured data sources.

Discover:

- SONiC build/version
- platform kind
- routing configuration mode
- structured CLI outputs
- Redis DB accessibility
- patch/checkpoint capability
- gNMI service
- gNMI models/encodings
- front-panel mapping

Representative reads:

- device facts/version
- SONiC services
- interfaces
- interface counters
- BGP neighbors
- routing table
- ConfigDB
- startup-config digest
- selected read-only operational DB data

Prefer structured JSON. Text parsers require versioned fixture contract tests.

## Network as Code generation

From canonical intent generate:

- Containerlab topology
- SONiC candidates
- Ansible inventory
- validation expectations
- telemetry/gNMI targets
- Prometheus targets
- required dashboard metadata

Generation must be deterministic.

CLI:

netops intent validate
netops intent show
netops generate
netops plan --target <selector>
netops diff --plan <plan-id>
netops snapshot create
netops validate --suite <offline|live|change>
netops telemetry capabilities
netops telemetry probe
netops drift detect
netops jobs show <job-id>
netops evidence verify <bundle>

Do not expose arbitrary remote shell as a normal CLI feature.

## Change planning and immutable approvals

A ChangePlan contains:

- plan ID
- created time
- creator
- git SHA
- dirty-tree status
- intent SHA-256
- generated manifest SHA-256
- targets
- current-state snapshot digest
- diff
- precheck result digest
- risk classification
- blast radius
- approval requirement
- expiry
- recovery strategy
- ordered operations

Approval contains:

- approval ID
- approver
- exact plan ID/digest
- timestamp
- expiry
- optional scope/reason

Recompute preconditions before execution. Changed conditions make the plan STALE.

## Durable job state machine

Do not use FastAPI BackgroundTasks for network change jobs.

For MVP use a dedicated worker backed by SQLite WAL or another justified durable local store.

States:

CREATED
PLANNED
WAITING_APPROVAL
APPROVED
ACQUIRING_LOCKS
PRECHECKING
RUNNING
VALIDATING
SUCCEEDED
FAILED
ROLLBACK_REQUIRED
ROLLING_BACK
ROLLED_BACK
RECOVERY_REQUIRED
CANCELLED
STALE

Rules:

- validated transitions
- append-audited history
- idempotency keys
- worker leases/heartbeats
- device locks with fencing
- safe restart points
- uncertain writes become RECOVERY_REQUIRED
- no blind retry
- cooperative cancellation

## Ansible strategy

First verify a community-SONiC-compatible collection or connection plugin.

Do not assume Dell Enterprise SONiC modules work with upstream community SONiC.

If no suitable native collection is verified, use Ansible as orchestration while reusing the Python netops360 package through a controller-side module/action/plugin or delegated controller execution.

Playbooks:

- precheck.yml
- backup.yml
- plan.yml
- deploy_canary.yml
- deploy_batch.yml
- postcheck.yml
- rollback.yml
- recovery.yml

Requirements:

- idempotency
- check/dry-run where meaningful
- serial/canary execution
- stop gate after failures
- no simultaneous disruptive spine changes
- no simultaneous loss-risk changes to both leaf uplinks
- per-host evidence

An unchanged second execution performs no change.

## Backup, rollback, and recovery

Back up before writes:

- device identity/version
- running ConfigDB
- startup configuration
- routing state
- generated intent/config digest
- time and plan ID

Protect secret-bearing backups.

Rollback is only successful after configuration, services, BGP and reachability validate.

If rollback cannot safely recover, enter RECOVERY_REQUIRED.

Define bounded retention for evidence/backups.

## Validation framework

pytest markers:

unit
contract
offline
integration
change
failure
e2e
slow
requires_lab
requires_gnmi

Offline:
- schemas
- IP uniqueness
- links
- BGP relationships
- policy invariants
- deterministic rendering
- management-route leakage prevention

Contract:
- captured real SONiC outputs tagged with build/version

Live:
- reachability
- services
- interface states
- IP addressing
- BGP
- routes
- ECMP where meaningful
- host data-plane connectivity
- management-bypass negative test
- running/intended comparison
- startup state when applicable

Change:
- before/after BGP
- routes
- interfaces
- reachability
- services
- config
- telemetry

Failure:
- timeout
- malformed output
- stale approval
- changed state after approval
- partial apply
- lock loss
- worker restart
- duplicate webhook
- out-of-order alerts
- missing gNMI path
- stream disconnect/reconnect
- Prometheus timeout
- counter reset
- vanished series
- rollback failure

Unavailable live tests skip explicitly, not silently mock.

## Telemetry

### Polling exporter

Collect:

netops_device_up
netops_interface_admin_up
netops_interface_oper_up
netops_interface_rx_bytes_total
netops_interface_tx_bytes_total
netops_interface_rx_errors_total
netops_interface_tx_errors_total
netops_bgp_neighbor_up
netops_bgp_established_neighbors
netops_route_count
netops_sonic_service_up
netops_validation_success
netops_config_drift
netops_collection_duration_seconds
netops_collection_errors
netops_telemetry_last_success_timestamp_seconds

Use counters only for monotonically increasing counters and tolerate resets.

Use gauges for current state.

Avoid unbounded labels.

Avoid permanently retaining vanished metric labels.

### gNMI streaming

Before subscriptions:

1. verify gNMI exists
2. discover endpoint/TLS/auth
3. call Capabilities
4. record models/encodings/version
5. probe paths
6. create STREAM subscription
7. verify initial synchronization
8. observe a real update
9. test reconnect

Do not hardcode OpenConfig paths before target discovery.

Support SAMPLE and ON_CHANGE only when proven.

If gNMIc exports Prometheus metrics, configure expiration.

Streaming remains BLOCKED until real streaming data is observed.

## Prometheus, Grafana and Alertmanager

Provision with Compose.

Pin project container versions/digests where practical.

No Docker socket mounts into application/monitoring services.

Grafana dashboards are provisioned from Git with stable UIDs.

Dashboards:

1. Network Operations Overview
2. SONiC Device Health
3. Interface Analytics
4. BGP and Routing
5. Automation Operations

Show stale/no-data honestly.

Use Alertmanager grouping/dedup/inhibition.

Alerts:

- device unreachable
- BGP down
- unexpected interface down
- error rate
- SONiC service down
- stale telemetry
- config drift
- validation failure
- stuck job
- recovery required

## SLI/SLOs

Create measurable lab SLOs.

Examples:

- deterministic intent validation
- reproducible plan digest
- telemetry freshness
- measured alert-detection bound
- every write ends in validated success, validated rollback, or explicit recovery-required
- durable jobs survive API restart
- canary failure blocks remaining deployment

Establish baselines before setting arbitrary latency numbers.

## Alert ingestion and replay safety

Webhook ingestion must:

- authenticate/restrict source
- validate schema and body size
- fingerprint alerts
- deduplicate
- handle firing/resolved idempotently
- tolerate replay/out-of-order events
- record lifecycle
- rate limit

Alerts create incidents; they do not directly execute configuration.

## Controlled remediation

Alert/failure
→ correlate incident
→ diagnose
→ compare intent/actual
→ classify cause
→ candidate remediation
→ safety policy
→ immutable plan
→ approval
→ locks
→ one bounded action
→ validation
→ close/escalate

Allowlist actions.

Do not auto-fix physical link loss, unknown causes, full device outages, or maintenance shutdowns.

## Fault injection

Disabled by default:

- admin-down leaf-spine link
- alter BGP neighbor
- controlled ConfigDB drift
- stop SONiC node
- disconnect fabric link

Each requires:

- prechecks
- blast radius
- explicit authorization
- expected behavior
- restore
- abort
- evidence

Never run destructive scenarios in normal CI.

## FastAPI

Endpoints:

GET  /health
GET  /ready
GET  /api/v1/devices
GET  /api/v1/devices/{device}
GET  /api/v1/devices/{device}/interfaces
GET  /api/v1/devices/{device}/bgp
GET  /api/v1/devices/{device}/routes
GET  /api/v1/devices/{device}/services
GET  /api/v1/topology
GET  /api/v1/config/drift
POST /api/v1/plans
GET  /api/v1/plans/{plan_id}
POST /api/v1/plans/{plan_id}/approve
POST /api/v1/plans/{plan_id}/execute
POST /api/v1/jobs/{job_id}/cancel
GET  /api/v1/jobs/{job_id}
POST /api/v1/validation/runs
GET  /api/v1/validation/runs/{run_id}
GET  /api/v1/incidents
GET  /api/v1/incidents/{incident_id}
POST /api/v1/alerts/webhook
POST /api/v1/incidents/{incident_id}/remediation-plan
POST /api/v1/remediation/{plan_id}/approve
GET  /metrics

API creates durable jobs; it does not perform long network writes in the request process.

Implement:

- typed models
- scoped authorization
- idempotency
- request limits
- rate limiting where useful
- correlation IDs
- structured errors
- readiness checks
- audit logging
- protected docs in hardened mode if necessary

Bind localhost by default.

## Audit/evidence

Persist append-only audit events.

Evidence manifests contain:

- bundle version
- run/job ID
- times
- git revision
- profile
- SONiC build
- intent/config hashes
- targets
- operation
- preconditions
- approvals
- non-secret lock/fencing identifiers
- steps
- sanitized outputs
- validation
- rollback/recovery
- limitations
- hashes

Implement netops evidence verify.

Optional stretch: sign manifests.

## CI/CD and supply chain

PR CI on GitHub-hosted runners:

- format/lint
- types
- unit tests
- contract tests
- offline validation
- deterministic generation
- dependency scanning
- secret scanning
- CodeQL where appropriate
- SBOM for releasable artifacts

Use least-privilege GITHUB_TOKEN.

Pin third-party actions by full SHA or workflow dependency lockfile.

Use Dependabot.

Do not use pull_request_target to execute untrusted PR code.

Live lab deployment:

- trusted isolated preferably ephemeral self-hosted runner
- no untrusted PR execution
- environment protection/manual approval
- exact revision/plan verification
- target allowlist

Separate PR build trust from deployment trust.

Generate dependency locks, SBOM, hashes, and provenance/attestations for releases.

Do not claim attestations prove security.

## Container hardening

For project-owned containers:

- multi-stage builds
- non-root where possible
- read-only FS where practical
- drop capabilities
- no privileged mode
- no host network without justification
- no Docker socket
- health checks
- version/digest pins
- scanning
- SBOM

Document Containerlab/SONiC lab privileges separately.

## Observe NetOps360 itself

Metrics:

- API requests/latency/errors
- worker heartbeat
- job counts/durations
- active locks
- lock failures
- stale jobs
- collector duration/errors
- freshness
- webhook received/dedup/rejected
- remediation attempts/results

Use structured correlated logs.

OpenTelemetry is optional hardening, not mandatory technology count.

## Performance/scale tests

Without pretending to measure ASIC forwarding scale, test:

- 5/50/500 synthetic inventory generation
- bounded concurrent collection
- modest API load
- worker restart recovery
- alert burst dedup
- metric cardinality budget

Record CPU, RAM, duration and failures.

## Runbooks

Create runbooks for:

- lab startup failure
- SONiC service unhealthy
- BGP failure
- route missing
- connectivity failure
- stale plan
- mid-batch deploy failure
- rollback failure
- worker crash
- stuck lock
- gNMI unavailable
- stream disconnect
- stale telemetry
- Prometheus down
- alert storm
- DB unavailable
- credential/cert rotation
- backup restore
- evidence verification

Each has symptoms, safe diagnostics, decisions, recovery, stop/escalation conditions, evidence.

## Vertical slices

Slice A — foundation/offline intent
Gate:
- install from lockfile
- lint/type/unit pass
- intent validates
- deterministic generation
- ADRs/docs

Slice B — minimal SONiC fabric
Gate:
- real SONiC confirmed
- interface mapping confirmed
- BGP established
- host1-host2 connectivity
- management-bypass negative proof
- evidence bundle

Slice C — full fabric/ECMP
Gate:
- 2 spines, 3 leaves, 3 hosts
- six eBGP links / twelve device-side neighbor views
- all hosts reachable
- one uplink failure preserves connectivity
- ECMP evidence

Slice D — plan/apply/validate
Gate:
- immutable plan
- stale plan rejection
- bound approval
- canary
- no-op second apply
- post-validation
- tested rollback/recovery

Slice E — observability
Gate:
- polling metrics
- Prometheus scrape
- Grafana live dashboards
- stale-data handling
- failure alert

Slice F — gNMI
Gate:
- Capabilities
- discovered path
- STREAM
- initial sync
- real update
- reconnect

If image cannot support it, BLOCKED with evidence.

Slice G — incidents/remediation
Gate:
- alert dedup
- restart durability
- approval
- replay rejection
- fencing
- validated recovery

Slice H — CI/supply-chain
Gate:
- least privilege
- locked actions
- offline PR CI
- SBOM
- separated live deploy trust

## Status and traceability

Statuses:

NOT_STARTED
IN_PROGRESS
IMPLEMENTED
TESTED_OFFLINE
TESTED_LIVE_VS
TESTED_LIVE_VM
TESTED_HARDWARE
BLOCKED
DEFERRED

Maintain docs/traceability.md:

- requirement ID
- implementation
- tests
- evidence
- status
- limitation

Do not conflate implemented with tested.

## Claude Code execution strategy

Create a concise CLAUDE.md containing only durable project instructions:

- mission/non-goals
- commands
- source-of-truth locations
- safety constraints
- test commands
- architecture invariants
- status/ADR locations

Keep full specification in docs/project_spec.md.

Maintain docs/implementation_status.md and docs/progress.md.

Before compaction or milestone end write:

- current slice
- completed work
- test results
- blockers
- next smallest step
- uncommitted work

On new session read:

- CLAUDE.md
- project_spec.md
- implementation_status.md
- latest ADRs
- git status

Use subagents selectively for:

- official-doc verification
- security review
- parser review
- dependency/license review
- threat-model review

Avoid parallel overlapping writes.

Use permissions/hooks as deterministic safeguards.

Propose .claude/settings.json that:

- allows safe reads/test/lint
- asks for Docker/Containerlab mutation and installs
- denies destructive git, force pushes, broad deletion, firewall/network mutation
- denies access to secret/private-key paths unless explicitly required

Use hooks for deterministic guards/formatting where useful.

For every slice:

1. inspect
2. verify external facts
3. ADR if needed
4. smallest failing test
5. implement
6. targeted tests
7. broader tests
8. evidence
9. status/traceability update
10. report actual results

Prefer functional vertical paths over empty skeletons.

## Make targets

make doctor
make setup
make lint
make format
make typecheck
make test
make test-unit
make test-contract
make test-integration
make test-failure
make intent-validate
make generate
make plan
make lab-up-minimal
make lab-up
make lab-status
make lab-health
make lab-down
make snapshot
make validate
make validate-pre
make validate-post
make telemetry-up
make telemetry-down
make telemetry-status
make api-up
make worker-up
make demo
make evidence-verify
make clean

make clean must only remove project-owned resources and never run broad Docker prune operations.

## Documentation

Create Mermaid diagrams for:

- architecture
- trust boundaries
- topology
- SONiC internals
- intent → generated artifacts
- plan/approval/apply state machine
- validation
- telemetry
- incident/remediation
- CI trust boundaries

Document virtual-vs-hardware limitations.

docs/demo.md must distinguish expected, observed and simulated output.

## Final demo

Show:

1. doctor
2. pinned SONiC build identity
3. minimal lab
4. full lab
5. six BGP adjacencies
6. host connectivity
7. bypass negative test
8. intent change
9. deterministic generation
10. plan/diff
11. approval
12. canary
13. validation
14. no-op reapply
15. telemetry
16. Prometheus
17. Grafana
18. controlled link failure
19. redundant forwarding
20. alert
21. incident
22. remediation plan
23. approval/execution where appropriate
24. recovery validation
25. evidence verification

Measure actual detection/recovery times rather than inventing targets.

## Completion criteria

MVP completion requires live evidence for:

- SONiC fabric
- canonical intent
- deterministic generation
- safe plan/apply
- validation
- polling telemetry
- dashboards
- alerting
- durable jobs/approvals
- CI controls

Hardening additionally requires:

- actual gNMI streaming where a compatible image exists
- TLS/security hardening
- restart/failure tests
- supply-chain evidence
- recovery runbooks

Anything unverified remains BLOCKED or DEFERRED.

## Start now

Begin with read-only discovery.

1. Inspect repository and environment.
2. Research current official compatibility facts.
3. Save this specification as docs/project_spec.md.
4. Create a concise CLAUDE.md derived from it.
5. Create research_sources.md, environment.md, compatibility_matrix.md, implementation_status.md, progress.md, traceability.md and initial ADRs.
6. Propose the first vertical slice and acceptance checks.
7. Do not perform privileged installation, image pulls, host-network changes or lab deployment before approval is required and obtained.
8. Once approved, complete Slice A and Slice B before progressing.

At every milestone report actual commands, actual results, changed files, evidence and blockers. Never fabricate success.
