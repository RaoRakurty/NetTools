# ADR-0005: Ansible integration strategy

- **Status:** Proposed (pending research on community-SONiC collections)
- **Date:** 2026-11-29

## Context
The spec forbids assuming that `dellemc.enterprise_sonic` works with community SONiC. Ansible should orchestrate (serial/canary, stop gates, per-host evidence). The safety logic (plans, approvals, locks, validation) must not be duplicated between Python and YAML.

## Options
1. A native community-SONiC collection, if one is verified.
2. **Ansible as orchestrator calling the `netops360` package** through a controller-side custom module/action plugin (`delegate_to: localhost`). The package owns plan/lock/apply/verify.
3. Raw `command`/`shell` modules over SSH. Rejected: no idempotency and an injection risk.

## Decision (proposed)
Option 2 unless research verifies Option 1. Playbooks control ordering (`serial`, `max_fail_percentage: 0`, separate spine plays). The Python package enforces the invariants, so they hold even when invoked without Ansible.

## Consequences
Ansible runs from the uv environment (`ansible-core` pinned in the lock). There is no device-side Ansible dependency.

## Verification evidence (to collect)
Research citations; a second-run no-change test (`changed=0`).

## Revisit triggers
A maintained, verified community-SONiC collection appears.
