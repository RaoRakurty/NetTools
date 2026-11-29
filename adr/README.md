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
| 0009 | Transport abstraction | Not started (Slice B) |
| 0010 | Telemetry collection modes | Not started (Slice E/F) |
| 0011 | Job execution architecture and persistence store | Not started (Slice D) |
| 0012 | Approval-binding model | Not started (Slice D) |
| 0013 | API authentication | Not started (Slice D/G) |
| 0014 | CI runner trust boundary | Not started (Slice H) |
