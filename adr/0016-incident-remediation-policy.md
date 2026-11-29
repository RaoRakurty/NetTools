# ADR-0016: Incident and remediation policy

- **Status:** Accepted (Slice G, live-verified)
- **Date:** 2026-11-29

## Context
Alerts must never execute configuration directly. Remediation must be narrow, approved and verifiable. Physical, unknown and maintenance conditions must not be "fixed" automatically (spec: Controlled remediation).

## Decision
**Pipeline:** Alertmanager webhook → dedup and lifecycle → correlate into an incident → read-only diagnosis (intent vs actual) → classify cause → candidate action from an **allowlist** → immutable remediation plan (same ChangePlan digest model, with its own prechecks: the fault must still be present and nothing else may differ) → approval → device locks and fencing → **one bounded action** → validation → RESOLVED, then CLOSED when the alerts clear.

**Ingestion rules:**
- Dedup key: fingerprint + status + startsAt.
- Whole-body replays are recorded as `replay`.
- A resolved alert without a prior firing is recorded `resolved_without_firing`. A firing whose startsAt is older than a recorded resolution is `stale_firing_after_resolved` and opens no incident.
- Rate limiting is a token bucket per source. Only the `alert-ingest` role is accepted.

**Correlation:** an incident is keyed by failure domain. A link-scoped alert (BGP-down at either end, interface-down at either end of the same intent link) maps to `link:<a>-<z>`. Other alerts map to `device:<name>`.

**Cause classes and actions:**

| Cause | Action | Notes |
|---|---|---|
| CONFIG_DRIFT, port admin state | `restore-port-admin-state` (GCU patch back to intent) | Live-verified |
| CONFIG_DRIFT, owned FRR construct | `reapply-owned-frr` (declarative delta) | Live-verified |
| PROTOCOL_FAILURE (config intact, link up) | `reset-bgp-session` (single `clear bgp ipv4 unicast <peer>`, redundancy-aware) | Simulated fabric only |
| LINK_FAILURE, DEVICE_UNREACHABLE, TELEMETRY_LOSS, MAINTENANCE, UNKNOWN | **ESCALATED**, no plan | Live-verified for LINK_FAILURE |

**Automation level:** the worker auto-diagnoses and auto-proposes plans, but **never auto-executes by default** (`remediation_auto_execute: false`). If enabled, it still creates an immutable plan and a system approval record flagged in the audit log.

## Consequences
- **Measured** (`milestones/slice-g/`): alert firing about 50 s after the fault (rule `for:` plus scrape and group timing), incident about 65 s, plan about 89 s, closure 177–215 s with a human approval in the loop.
- FRR drift detection is slower (ConfigDrift `for: 2m`).

## Addendum (hardening pass): operator actions and reconcile race
- `netops incidents ack` and `netops incidents close --reason` exist, plus operator-role API equivalents. Close is allowed only from RESOLVED or ESCALATED, and is audited `MANUAL_INCIDENT_CLOSE`.
- Webhook reconcile now does read, decide and transition inside one `BEGIN IMMEDIATE` transaction. The perf suite had found 5–8% HTTP 500s under 32 concurrent deliveries, caused by a lost-race `CLOSED → RESOLVED` transition.
- `NetOpsIncidentOpenTooLong` routes to an `operator-attention` receiver, not the webhook, so it can't open an incident that keeps itself firing.

## Revisit triggers
More actions proposed; auto-execute requested; BFD or hardware making LINK_FAILURE distinguishable more precisely.
