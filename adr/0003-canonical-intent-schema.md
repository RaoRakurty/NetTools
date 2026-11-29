# ADR-0003: Canonical intent schema

- **Status:** Accepted (Slice A gate verified 2026-11-29: 117 offline tests incl. one negative test per rejection rule; deterministic generation)
- **Date:** 2026-11-29

## Context
The spec forbids duplicated hand-authored sources of truth. Inventory, rendered SONiC config, Containerlab topology, validation expectations and telemetry targets must all derive from one intent tree.

## Options
1. One `intent/fabric.yml` holding devices, links (each defined once as an A–Z pair), addressing and BGP, plus `policies.yml`, `telemetry.yml`, and `environments/{minimal,full}.yml` that **select** subsets of fabric objects (no redefinition).
2. Per-device files (devices/leaf1.yml …). Easy to edit, but links and BGP sessions become two-sided and can drift.
3. A NetBox-style external SoT. Too heavy for MVP.

## Decision (proposed)
Option 1:
- **Links are declared once** (`a: {device, port}`, `z: {device, port}`, `prefix`). Interface IPs and BGP neighbor relationships are *derived* from links plus device ASNs, so asymmetric neighbors cannot be expressed.
- Ports are named in a platform-neutral form in intent. The SONiC `EthernetN` name and the Containerlab `ethN` name are derived through a mapping table that becomes Verified only after observation on the pinned image (ADR-0002 evidence).
- Environments list device names. The validator checks closure: every link endpoint and policy reference in the selected environment exists in it.
- Pydantic v2 models plus cross-object validators implement the spec's rejection list (duplicates, overlaps, ASNs, mgmt leakage, unknown references, gateway mismatches, telemetry targets).
- Generated output goes to `artifacts/generated/<env>/` with `manifest.json` (sorted paths → SHA-256). Generation is byte-deterministic (sorted keys, no timestamps in artifacts; the manifest records the intent digest, not wall-clock time).

## Consequences
BGP configuration cannot be hand-tweaked per device outside policy objects, which is intentional. The schema needs a version field and a migration path.

## Verification evidence (to collect)
- Offline tests: one negative test per rejection rule; a golden-file determinism test (generate twice → identical manifest).

## Revisit triggers
Multi-site or scale beyond tens of devices; a need for an external SoT.
