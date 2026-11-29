# ADR-0015: Fabric BGP timers for failure detection

- **Status:** Accepted (intent + renderer done offline; live deployment through the Slice D pipeline, re-measured)
- **Date:** 2026-11-29

## Context
In the Slice C uplink-failure scenario, `config interface shutdown` on a leaf port converged the leaf in 2.6 s. But **the spine's end of the containerlab veth kept carrier**, so the spine kept the session until FRR's hold timer expired. Under `frr defaults traditional` that timer is 180 s: we measured 125.6–164.6 s.
Remote leaves kept ECMP-hashing some flows onto that spine, which blackholed one flow for 159.9 s in the leaf3/spine2 run (`artifacts/evidence/milestones/slice-c/20261129T060835Z-*`). On hardware, loss of light would usually drop the peer's link. A unidirectional fault, a failed optic, or a hung control plane would not, and those are exactly the cases where hold timers matter.

## Options
1. Keep the defaults (60/180). This leaves an unacceptable blackhole window.
2. **Fabric-wide `timers bgp 3 9`** (keepalive 3 s, hold 9 s), a common data-centre setting.
3. BFD. Sub-second detection, but BFD is an explicit spec non-goal before MVP, and bfdd is disabled in this image (`bfdd=no`).
4. More aggressive timers such as 1/3. That raises the false-positive risk on a shared 4-core host running EVE-NG labs.

## Decision
Option 2, declared in intent (`bgp.timers`) and validated:
- Hold is at least 3 s, at least 3× keepalive, and never 0.
- The renderer emits a `timers bgp K H` line under `router bgp`. FRR 10.4.1 renders it exactly that way (observed on a throwaway node, 2026-11-29). It reports `bgpTimerConfiguredHoldTimeMsecs` and the negotiated `bgpTimerHoldTimeMsecs` per neighbor.

**Deployment semantics:** hold time is negotiated in the BGP OPEN message, so existing sessions keep 180 s until they re-establish. Deploying this change therefore means:
1. Apply the config.
2. Reset sessions **one at a time**, with redundancy awareness: never both uplinks of a leaf at once, never both spines at once.
3. Verify the negotiated hold time is 9000 ms on all 12 views.

## Consequences
- Expected worst-case far-side detection becomes about 9 s, to be re-measured with the same scenario.
- Keepalive traffic is negligible at this scale.
- Under heavy host CPU contention a 9 s hold could flap. The exporter's BGP metrics and alerts would show that, and the timers can be relaxed in intent.

## Measured result (2026-11-29, after deployment via the Slice D pipeline)
| Scenario | Spine detection, before → after | Worst blackhole, before → after |
|---|---|---|
| leaf3/spine2 | 160.6 s → 8.15 s | 159.9 s → 7.07 s |
| leaf1/spine1 | 125.6 s → 9.56 s | none → none |

All 12 views negotiated hold 9000 ms, and each reset re-established in about 2.1 s (`milestones/slice-d/20261129T065544Z-*`, `milestones/slice-c-timers/`).

## Verification evidence
- Offline: `tests/unit/test_bgp_timers.py` (schema, rendering on every switch, differ add/noop/remove).
- Live: the Slice D deployment evidence plus uplink-failure re-measurement (`artifacts/evidence/milestones/slice-c-timers/`).

## Revisit triggers
BFD enabled post-MVP; observed flapping; hardware deployment.
