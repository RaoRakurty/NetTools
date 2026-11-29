# NetOps360 architecture

A companion to `docs/topology.md` (the network) and `docs/threat_model.md` (trust boundaries). It covers the software: what runs, where intent flows, and how a change travels safely from Git to a switch. Written for training and interviews. Each section ends with **Why** notes.

---

## 1. System view

```mermaid
flowchart LR
  subgraph Git["Git (single source of truth)"]
    INTENT["intent/<br/>fabric · policies · telemetry · environments"]
  end
  subgraph Host["EVE-NG lab host"]
    CLI["netops CLI<br/>(Typer)"]
    ANS["Ansible<br/>(controller-side module)"]
    API["FastAPI<br/>127.0.0.1 / 172.31.250.1:8000"]
    WRK["Worker<br/>(only change executor)"]
    DB[("SQLite WAL<br/>plans · approvals · jobs ·<br/>locks · incidents · audit")]
    GEN["Generator<br/>artifacts/generated/<env>"]
    EXP["Polling exporter<br/>172.31.250.1:9180"]
    EVD[("Evidence bundles<br/>artifacts/evidence")]
    subgraph Compose["compose: netops360-telemetry (172.31.250.0/24)"]
      PROM[Prometheus]
      AM[Alertmanager]
      GRAF[Grafana]
    end
    subgraph Lab["Containerlab: netops360-<env>"]
      SW["SONiC switches<br/>(docker-sonic-vs 202511)"]
      HOSTS["Linux hosts"]
    end
  end
  INTENT --> GEN
  CLI --> GEN
  CLI --> DB
  ANS --> CLI
  API --> DB
  WRK --> DB
  WRK -- "docker exec (argv)" --> SW
  CLI -- "read-only" --> SW
  EXP -- "read-only docker exec" --> SW
  PROM --> EXP
  PROM --> API
  PROM --> AM
  AM -- "webhook (alert-ingest token)" --> API
  GRAF --> PROM
  WRK --> EVD
  CLI --> EVD
```

**Why**
- **A modular monolith:** one Python package, a few processes (CLI, API, worker, exporter). That's enough for one engineer, with no microservices or queue brokers.
- **The worker is the only process that writes to devices.** The API only queues durable jobs (ADR-0011). Collectors and the exporter are read-only.
- **No container gets the Docker socket.** The host-side exporter and worker hold Docker access instead (threat model T8).

---

## 2. Intent → generated artifacts

```mermaid
flowchart TB
  F[fabric.yml] & P[policies.yml] & T[telemetry.yml] & E["environments/<env>.yml"] --> V{"Pydantic + cross-object<br/>validation<br/>(collect every violation)"}
  V -- violations --> X["exit 1, list all"]
  V -- ok --> D["Derived EnvironmentModel<br/>(sessions derived from links)"]
  D --> C1["containerlab/topology.clab.yml"]
  D --> C2["sonic/<dev>/config_db.base.json<br/>(GCU candidate)"]
  D --> C3["sonic/<dev>/frr.conf<br/>(FRR-native, single writer)"]
  D --> C4["model/<dev>.json"]
  D --> C5["ansible/inventory.yml"]
  D --> C6["validation/expectations.json<br/>(sessions, routes, ECMP paths)"]
  D --> C7["telemetry/prometheus_targets.json"]
  C1 & C2 & C3 & C4 & C5 & C6 & C7 --> M["manifest.json<br/>SHA-256 of every file + intent digest"]
```

**Why**
- **One canonical tree means there's no hand-maintained inventory that can drift.** BGP neighbors are *derived* from links, so an asymmetric session can't even be written down.
- **Byte-deterministic output** (sorted keys, no timestamps). `netops generate --check` turns "someone hand-edited a generated file" or "forgot to regenerate" into a CI failure.

---

## 3. A change, end to end

```mermaid
sequenceDiagram
  autonumber
  actor Op as Operator
  participant API as API / CLI
  participant DB as SQLite (plans, approvals, jobs, locks)
  participant W as Worker
  participant SW as Switches
  Op->>API: plan --env full --target all
  API->>SW: read snapshot (managed CONFIG_DB + owned FRR) + prechecks
  API->>DB: store ChangePlan (digest over every field)
  Op->>API: approve <plan> (bound to digest, expiry, single use)
  Op->>API: execute <plan> (202 + job id)
  W->>DB: claim job (lease + heartbeat)
  W->>DB: acquire device locks (sorted) → fencing tokens
  W->>SW: re-snapshot + re-precheck → digest mismatch? → STALE (0 writes)
  loop canary leaf → batches (never both spines / both uplinks)
    W->>DB: verify fencing token
    W->>SW: backup · GCU checkpoint · apply delta · reset sessions one at a time
    W->>SW: postconditions + postchecks
    alt failure
      W->>SW: GCU rollback + compensating FRR → validate
      W->>DB: ROLLED_BACK (or RECOVERY_REQUIRED if unsure)
    end
  end
  W->>SW: config save + write memory, verify digests
  W->>DB: SUCCEEDED + evidence bundle
```

### Job state machine (as implemented in `src/netops360/jobs/states.py`)

```mermaid
stateDiagram-v2
  [*] --> CREATED
  CREATED --> PLANNED
  PLANNED --> WAITING_APPROVAL
  PLANNED --> APPROVED: empty change (no approval needed)
  WAITING_APPROVAL --> APPROVED
  APPROVED --> ACQUIRING_LOCKS
  ACQUIRING_LOCKS --> PRECHECKING
  PRECHECKING --> RUNNING
  RUNNING --> VALIDATING
  VALIDATING --> SUCCEEDED
  RUNNING --> ROLLBACK_REQUIRED
  VALIDATING --> ROLLBACK_REQUIRED
  ROLLBACK_REQUIRED --> ROLLING_BACK
  ROLLING_BACK --> ROLLED_BACK
  RUNNING --> RECOVERY_REQUIRED: uncertain write
  VALIDATING --> RECOVERY_REQUIRED
  ROLLBACK_REQUIRED --> RECOVERY_REQUIRED
  ROLLING_BACK --> RECOVERY_REQUIRED: rollback failed
  PLANNED --> STALE
  WAITING_APPROVAL --> STALE
  APPROVED --> STALE
  ACQUIRING_LOCKS --> STALE
  PRECHECKING --> STALE: state changed since plan
  ACQUIRING_LOCKS --> FAILED
  PRECHECKING --> FAILED
  RUNNING --> FAILED
  VALIDATING --> FAILED
  CREATED --> CANCELLED
  PLANNED --> CANCELLED
  WAITING_APPROVAL --> CANCELLED
  APPROVED --> CANCELLED
  ACQUIRING_LOCKS --> CANCELLED
  PRECHECKING --> CANCELLED
  RUNNING --> CANCELLED: only before any write
  SUCCEEDED --> [*]
  ROLLED_BACK --> [*]
  RECOVERY_REQUIRED --> [*]
  FAILED --> [*]
  STALE --> [*]
  CANCELLED --> [*]
```

**Why**
- **Approval binds to content, not to an ID.** If anything relevant changed between approve and execute (git SHA, intent, generated artifacts, device state, prechecks), the job goes STALE before writing anything. Demonstrated live: `milestones/slice-d/20261129T064851Z-*`.
- **Fencing tokens:** a worker that lost its lease (GC pause, crash, partition) is refused at its next write, even if it still believes it holds the lock.
- **There are no blind retries.** An uncertain write ends in RECOVERY_REQUIRED, holds its locks, and waits for a human. Proven by killing a worker with SIGKILL mid-write.
- **Redundancy awareness:** the canary is a leaf, spines change serially, and BGP sessions are reset one at a time. The ADR-0015 rollout never left a leaf without a path.

---

## 4. Validation layers

```mermaid
flowchart LR
  O["Offline<br/>schema · invariants · determinism<br/>(GitHub-hosted CI)"] --> K["Contract<br/>parsers vs captured real outputs<br/>(sonic-vs 202511/1290417)"]
  K --> L["Live (non-disruptive)<br/>identity · mapping · services · IPs · BGP ·<br/>routes FRR/kernel/APPL_DB · ECMP ASIC_DB ·<br/>host pings · running = intended · saved = running"]
  L --> FAULT["Live (disruptive, authorized)<br/>bypass negative · uplink failure · fabric isolation"]
  L --> CH["Change suite<br/>before/after BGP · routes · services · config"]
```

**Why**
- **Each layer catches what the previous one can't.** Offline tests can't see the device, and live checks can't run in untrusted CI.
- **Disruptive tests need explicit authorization** (`NETOPS360_ALLOW_FAULTS=1` / `--with-faults`) and never run in CI.
- **Mocks are only allowed in clearly named unit fixtures.** Live tests skip with a reason when the lab is absent.

---

## 5. Telemetry and alerting

```mermaid
flowchart LR
  SW["SONiC switches"] -- "docker exec (read-only)<br/>vtysh json · redis-cli · ip -j -s link" --> EXP["Exporter<br/>poll 15 s, bounded concurrency"]
  EXP -- "/metrics" --> PROM["Prometheus<br/>23 rules (19 alerts + Watchdog dead-man switch)"]
  API["API /metrics<br/>jobs · locks · webhook"] --> PROM
  PROM --> GRAF["Grafana<br/>5 dashboards (stable UIDs)"]
  PROM -- alerts --> AM["Alertmanager<br/>group · dedup · inhibit"]
  AM -- "webhook" --> API
  API --> INC["Incidents → diagnosis →<br/>remediation plan (approval required)"]
```

**Why**
- **Stale data is shown honestly.** When the exporter stops, panels show no data rather than the last value, and `TelemetryStale` fires. In the drill, ExporterDown fired at +36 s and TelemetryStale at +81 s.
- **Inhibition:** a device-unreachable alert suppresses that device's BGP, interface and service alerts, so one fault doesn't page five times.
- **Alerts never execute configuration.** They open incidents, and remediation goes through the same plan/approval pipeline (Slice G).

---

## 6. CI/CD trust domains (ADR-0014)

```mermaid
flowchart TB
  subgraph Untrusted["PR code (untrusted)"]
    PR["pull_request"] --> GHR["GitHub-hosted runner<br/>contents: read · no secrets"]
    GHR --> J["lint · mypy · unit/contract/offline ·<br/>generate --check · pip-audit · gitleaks ·<br/>promtool/amtool · SBOM · CodeQL"]
  end
  subgraph Release["Release (tag v*)"]
    TAG --> REL["build · SBOM · checksums ·<br/>provenance attestation"]
  end
  subgraph Deploy["Deploy (trusted)"]
    WD["workflow_dispatch + lab environment<br/>(required reviewers)"] --> SH["self-hosted ephemeral runner<br/>(netops360-lab label)"]
    SH --> LV["exact-SHA check · env allowlist ·<br/>non-disruptive validate · evidence"]
  end
  Untrusted -. "never reaches" .-x SH
```

**Why**
- **The lab host is root-equivalent and shares a kernel with EVE-NG.** Untrusted code must never run there.
- **Every action is pinned by SHA,** and a policy test enforces it.
- **Attestations prove where an artifact was built, not that it's secure.**

---

## 7. Package map

| Package | Responsibility |
|---|---|
| `domain/`, `inventory/` | Intent models, validation, derivation |
| `rendering/` | Deterministic artifact generation (topology, CONFIG_DB, FRR, expectations, manifest) |
| `transports/` | `DockerExecTransport` (argv only), `MockTransport` (tests), SSH (Slice F) |
| `sonic/` | `SonicClient` structured reads, GCU patching, FRR parser/differ, apply with postconditions |
| `lab/` | Containerlab lifecycle, readiness gate, bootstrap |
| `validation/` | Live and change suites |
| `scenarios/` | Authorized fault injection with restore and evidence |
| `planning/`, `jobs/`, `deployment/` | ChangePlan, durable jobs, worker, executor, rollback |
| `api/` | FastAPI, scoped tokens, audit |
| `telemetry/` | Exporter, stack status, gNMI (Slice F) |
| `evidence/` | Bundles, hashing, redaction, verify |
