# ADR-0002: Lab host and SONiC platform

- **Status:** Accepted (Docker 29.10.1 + Containerlab 0.83.0 installed 2026-11-29; sonic-vs nodes observed running)
- **Date:** 2026-11-29

## Context
- The user directed that **all network devices be built on this server**: the EVE-NG Pro 6.2 host (Ubuntu 22.04, kernel 6.7.5-eveng, 4 cores without SMT, 31 GiB RAM, 162 GB free, VT-x, `/dev/kvm`). See `docs/environment.md`.
- The spec mandates community SONiC on Containerlab: `sonic-vs` primary, `sonic-vm` fallback.
- Docker and Containerlab are not installed. `sudo` requires a password.
- EVE-NG bridges lab traffic through `pnet*` Linux bridges. Docker Engine by default enables IP forwarding and sets the iptables FORWARD policy to DROP, which can break bridged EVE-NG traffic if bridge netfilter is active.

## Options
1. **Containerlab `sonic-vs` (docker-sonic-vs) on this host.** One container per switch, light on CPU/RAM, native fit for the spec.
2. **Containerlab `sonic-vm` (vrnetlab-wrapped QEMU) on this host.** Closer to a full SONiC system, but each node is a VM. Five nodes would oversubscribe 4 cores.
3. **SONiC as EVE-NG native QEMU nodes.** Uses the existing hypervisor, but violates the spec's Containerlab requirement and is not scriptable through Containerlab topology files.
4. A separate lab VM. Rejected by user directive.

## Decision (proposed)
Option 1, with Option 2 held as a per-capability fallback (for example, if a needed service such as gNMI is absent from the docker-sonic-vs image). Option 3 is rejected.

Docker installation on this host must keep EVE-NG bridged traffic working. Before installing, we will:
- review the Docker daemon packet-filtering options (documented in `docs/research_sources.md` once verified) and decide on an explicit `daemon.json`, shown to the user before it is applied;
- snapshot the iptables/nft ruleset and `ip_forward` before and after install, as evidence;
- smoke-test an existing EVE-NG lab bridge after install, if the user has one to test with.

## Consequences
- Containerlab requires root (or equivalent) to create namespaces/veths. The lab-up commands are privileged operations that go through the approval policy.
- Membership in the `docker` group is effectively root. Whether to add `rao` is the user's call. The alternative is `sudo containerlab`.
- CPU contention with concurrently running EVE-NG labs. `make lab-up` will check load average and free RAM first.
- Results are tagged `platform: sonic-vs`. No ASIC claims.

## Verification evidence (to collect)
- `containerlab version`, `docker version`, image digest of the pinned docker-sonic-vs.
- `show version` from a running node, confirming community SONiC build identity.
- Interface-mapping proof (Containerlab `ethN` ↔ SONiC `EthernetX`) from a running node.
- iptables/nft and `ip_forward` before/after Docker install.

## Revisit triggers
- The docker-sonic-vs image lacks a capability required by a slice gate (for example gNMI or GCU) → evaluate sonic-vm for that capability.
- Host contention makes lab runs unreliable.
- Docker install measurably disrupts EVE-NG.

## Outcome (2026-11-29)
- The user granted full access, including root. Docker was installed from the official repo with `/etc/docker/daemon.json` = `ip-forward-no-drop: true`, `default-address-pools 172.31.0.0/16 /24`, and log rotation. Containerlab 0.83.0 was installed from the checksum-verified release `.deb` (the `trusted=yes` apt repo was avoided).
- Post-install: FORWARD policy is still ACCEPT and `br_netfilter` is not loaded. Docker's DROP rules are scoped to `docker0` (`artifacts/evidence/host-baseline/{pre,post}-docker-netfilter.txt`).
- `rao` was added to `docker` and `clab_admins`, which is root-equivalent and accepted for this single-user lab box. `rao` is **not** in sudoers.
- A 2-node probe lab confirmed sonic-vs runs on this kernel (`artifacts/evidence/probe-2026-11-29/`).
