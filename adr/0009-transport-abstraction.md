# ADR-0009: Transport abstraction

- **Status:** Accepted (Slice B, live-verified)
- **Date:** 2026-11-29

## Context
SONiC reads and writes must go through an auditable, injectable channel. Every operation must be recordable in evidence, and offline tests must not touch devices.

## Options
1. **`docker exec` into the Containerlab container** (argv list).
2. SSH to the management IP. docker-sonic-vs runs no sshd by default, and there are no credentials (`docker exec` gives root).
3. gNMI/REST. Absent in docker-sonic-vs (research §5).

## Decision
A `Transport` protocol (`run(argv, stdin, timeout) → CommandResult`, plus `identity` and `capabilities`) with:
- **`DockerExecTransport`** (primary): subprocess argv lists, never `shell=True`. Device names are validated against intent and mapped to `clab-netops360-<env>-<device>`.
- **`MockTransport`**: offline unit tests only, clearly named.
- **`SSHTransport`**: deferred. It will matter for sonic-vm or hardware.

Every invocation is recorded (argv, rc, redacted output, timings) into the evidence recorder.

## Consequences
The transport needs Docker access, which is root-equivalent (ADR-0002, threat model AR1). No credentials exist to leak today. When SSH or gNMI arrive, the credential provider gets injected through the same seam.

## Verification evidence
`tests/unit/test_transports*.py`; live bundles under `artifacts/evidence/milestones/slice-b/` list every operation.

## Addendum (2026-11-29): SSH transport is live
`SonicVmTransport` (`transports/sonic_vm.py`) reaches sonic-vm over key-only SSH:
- askpass is used only for the first bootstrap;
- `config` needs sudo;
- `supervisorctl` runs per container;
- vtysh delta files are copied into the bgp container rather than piped on stdin, which lost data.

The exporter polls leaf3 in 1 SSH exec (1.66 s), against 7 docker execs for a sonic-vs node. Evidence: `artifacts/evidence/milestones/slice-f-fabric/`.

## Revisit triggers
Moving to sonic-vm, hardware, or remote labs.
