# Architecture Decision Records

Format: `NNNN-short-title.md` with sections Status, Context, Options, Decision, Consequences, Verification evidence, Revisit triggers.
Status values: Proposed → Accepted → Superseded by NNNN. An ADR whose decision rests on UNVERIFIED facts stays Proposed.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-lab-host-and-platform.md) | Lab host and SONiC platform (sonic-vs on this EVE-NG host) | Accepted |
| [0003](0003-canonical-intent-schema.md) | Canonical intent schema | Accepted |
| [0004](0004-python-toolchain.md) | Python toolchain and dependency authority (uv) | Accepted |
| [0005](0005-ansible-integration.md) | Ansible integration strategy | Proposed |
| [0006](0006-sonic-image-selection.md) | SONiC image/build selection (202511 / 1290417) | Accepted |
| [0007](0007-bgp-config-ownership.md) | BGP configuration ownership (FRR-native, netops360 sole writer) | Accepted |
| [0008](0008-config-apply-rollback-semantics.md) | Config apply / rollback semantics (GCU + compensating FRR) | Accepted |
| [0009](0009-transport-abstraction.md) | Transport abstraction (docker exec; SSH deferred) | Accepted |
| [0010](0010-telemetry-collection-modes.md) | Telemetry collection modes (host polling exporter; gNMI blocked on sonic-vs) | Accepted |
| [0011](0011-jobs-and-persistence.md) | Job execution architecture and persistence store (SQLite WAL + worker, fencing) | Accepted |
| [0012](0012-approval-binding.md) | Approval-binding model (plan digest, single-use, revalidate → STALE) | Accepted |
| [0013](0013-api-authentication.md) | API authentication (hashed bearer tokens, scoped roles) | Accepted |
| [0014](0014-ci-runner-trust-boundary.md) | CI runner trust boundary | Accepted (not yet exercised on GitHub) |
| [0015](0015-bgp-timers.md) | Fabric BGP timers 3/9 for failure detection | Accepted |
| [0016](0016-incident-remediation-policy.md) | Incident and remediation policy (allowlist, escalate physical/unknown) | Accepted |
