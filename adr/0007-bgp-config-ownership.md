# ADR-0007: BGP configuration ownership

- **Status:** Accepted (based on observation of the pinned image; see evidence)
- **Date:** 2026-11-29

## Context
SONiC can own FRR configuration in several ways (research §3):
- **bgpcfgd** (templates rendered from CONFIG_DB, the `separated`/`unified` modes).
- **frrcfgd** (the Unified FRR Management interface, enabled by `frr_mgmt_framework_config=true`).
- **Native FRR** (the `split`/`split-unified` modes, where FRR files are user-owned).

The spec requires exactly one writer per device and requires that the mechanism be chosen *after* image discovery.

## Observed on docker-sonic-vs 202511 build 1290417 (`artifacts/evidence/probe-2026-11-29/`)
- **No `bgpcfgd` and no `frrcfgd`** in the image: no process, no Python module, no templates under `/usr/share/sonic/templates/bgpd` (`bgp-sa.txt`).
- `DEVICE_METADATA|localhost` has no `docker_routing_config_mode` (`facts-sa.txt`).
- Supervisor `[program:bgpd]` has `autostart=false`; Containerlab's PostDeploy is meant to start it.
- FRR 10.4.1, `frr defaults traditional`, so **`bgp ebgp-requires-policy` is on**.
- `vtysh -f` and `write memory` (to `/etc/frr/frr.conf`) work. `frr-reload.py` is **absent**.
- With explicit route-maps, two eBGP sessions came up, and FRR, the kernel, APPL_DB and ASIC_DB all showed a two-path ECMP route (`bgp-test-2.txt`).

## Options
1. Write CONFIG_DB BGP tables. **Rejected:** with no consumer daemon in this image, the writes would be inert. That would be a silent false success.
2. Rebuild the image with frrcfgd. **Rejected for MVP:** it diverges from the community artifact we pinned.
3. **Native FRR, with netops360 as the sole writer.** Rendered `frr.conf` fragments are applied with `vtysh` and persisted with `write memory`.

## Decision
Option 3.
- The renderer emits per-device FRR config: prefix-lists, route-maps, `router bgp`, neighbors, AF networks, explicit `maximum-paths`.
- Apply is declarative. Read the running config, diff only the constructs netops360 owns, apply the delta with `vtysh -f`, then re-read and verify. A second run must produce an empty delta.
- CONFIG_DB BGP tables stay **intentionally empty**. A validator check flags any BGP_* keys appearing there, as a sign of a second writer.
- `ebgp-requires-policy` stays **on**. Every session has explicit import/export route-maps that implement `intent/policies.yml`.

## Consequences
- The FRR differ only covers the constructs we render. Hand-made FRR config outside that scope is reported as drift and is not auto-removed.
- On `sonic-vm` (full image, bgpcfgd present), use the same ownership by setting `docker_routing_config_mode: split-unified` *before* first apply. To be verified if or when sonic-vm is used (Slice F).
- Interview point: "why not CONFIG_DB for BGP?" Because the consumer daemon isn't in the image. Writing there would look correct in Redis and do nothing. That is the difference between configuration state and effective state.

## Verification evidence
`artifacts/evidence/probe-2026-11-29/{bgp-sa.txt,facts-sa.txt,bgp-test-2.txt}`. Slice B live evidence bundles.

## Addendum (2026-11-29): sonic-vm leaf in the fabric
The sonic-vm image (same build 1290417) ships **bgpcfgd** and a factory BGP config (`router bgp 65100`, 32 `BGP_NEIGHBOR` entries). To keep exactly one writer, bootstrap does three things:
1. A GCU patch sets `docker_routing_config_mode=split-unified`, sets `bgp_asn` to the intent ASN and removes the factory `BGP_NEIGHBOR` entries.
2. It restarts the `bgp` service (about 16 s).
3. It **stops bgpcfgd**. On this image bgpcfgd has no split-mode guard, so it keeps writing FRR (for example `ip protocol bgp route-map RM_SET_SRC`) even in split-unified mode.

The FRR differ now also owns the `router bgp <factory ASN>` replacement and the `ip protocol … route-map` lines. A leftover `RM_SET_SRC` reference to a removed route-map made every BGP route inactive.

**Known limitation:** bgpcfgd starts again with the bgp container and re-adds a 2-line drift. The services check and the drift metric detect this, and re-running bootstrap repairs it. Evidence: `artifacts/evidence/milestones/slice-f-fabric/``captures/bgpcfgd-*.txt`.

## Revisit triggers
The image gains bgpcfgd/frrcfgd; we move to sonic-vm; we need features that are only practical through frrcfgd.
