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

## Addendum (2026-11-30): timer increases, and where resets go

**Live finding.** A real change raised the hold timer from 9 s to 12 s on all 5 switches (`bgp.timers` in `intent/fabric.yml`). The plan had a canary stage (leaf1), batch-1 (leaf2, leaf3), batch-2 (spine1) and batch-3 (spine2). Each leaf stage reset both of that leaf's uplinks from the leaf; the spine stages had no resets. Job b7beda6a failed `bgp-hold-time` at the canary leaf1 postcheck and was ROLLED_BACK. The rollback validated, and the other 4 devices received 0 writes. Fail closed was the right behaviour, but this change could never have succeeded. There were two defects:
1. **Wrong expectation.** The postcheck expected the negotiated hold to equal min(both ends' *intended* hold) = 12 s. Mid-rollout the spines still ran 9 s. OPEN negotiates min(local configured, peer configured), so leaf1's sessions came back at 9 s, which was correct. The same expectation was used for the reset no-op test, post-validation and reset planning.
2. **Wrong reset placement.** Resets were always planned from the leaf, in the leaf's stage. That works for a decrease, because the minimum drops as soon as the first end changes. For an increase, the minimum only rises once *both* ends run the new value, so a reset in the leaf stage cannot help.

The offline simulator already modelled min() and renegotiation only on reset. It never caught this because every simulated rollout was a decrease (180 → 9 s).

**Corrected semantics.**
- **Expectation** (postcheck, the reset no-op test, post-validation): negotiated = min(local intended hold, the **peer's live configured hold**). The peer's value is `bgpTimerConfiguredHoldTimeMsecs` read on the peer for this session. If the peer cannot be read, the check fails (fail closed).
- **Placement:** the planner reads each targeted session from both ends at plan time, then simulates the configured holds across the stage order. The initial values are the live ones. After an end's stage, that end runs its intended value. A reset is placed in **every stage where the negotiated value would change**, and it is issued from the end changed in that stage. So after every stage, negotiated = min(both ends' current configured hold), which is exactly what the postcheck verifies.
  - **Decrease:** the reset goes in the leaf stage, as before.
  - **Increase:** the reset goes in the later (spine) stage. The spine issues `clear bgp ipv4 unicast <leaf IP>`, one session at a time, and the existing guard still requires the leaf to keep another Established, prefix-carrying uplink. spine1 and spine2 stay in separate stages.
  - **Partial rollout:** a reset is planned only if min(new, peer's current value) differs from the negotiated value. For example, an increase on leaf1 alone negotiates 9 s and needs no reset.
  - **Uneven starting values** (ends running different holds): a session can be reset twice, at most once per end's stage. This deliberately differs from "reset once, when the final value is reached": otherwise the postcheck would see a session that should already have moved and fail it.
  - **Stale session** (a target whose negotiated hold already differs from min(configured) while neither end changes): the session still gets a reset-only stage, from the leaf when it is a target.
- **Executor:** before a reset, it recomputes min(local configured, peer's live configured). If the session already negotiated that value, the reset is a no-op. If the peer is unreadable, or the value differs from the plan's `negotiated_hold_after_ms`, the reset is refused and the job rolls back (NeedRollback, nothing written by that step).
- **Rollback:** devices are restored in reverse order, and sessions reset during apply are reset again by the same end (now including spine-side resets). Reverse order recreates each stage's configured state backwards, so every re-reset restores the min that held before that stage. Rollback validation adds `bgp-hold-consistent`: each session reset during the job must negotiate min(both ends' live configured hold).

**Plan schema and digest.** The `Operation` schema is unchanged. Reset operations carry two new `detail` keys, `negotiated_hold_before_ms` and `negotiated_hold_after_ms`, and a new reason text. These are inside the digested plan body, so only new plans change. Stored plans still load and verify. A plan built before this fix has no `negotiated_hold_after_ms`, so the executor skips the planned-value comparison and derives the expectation live. For an increase, such a plan fails closed: the spine postcheck fails and the job rolls back. Plans also expire within the plan TTL.

**Verification:** offline only, in `tests/unit/test_bgp_timer_rollout.py` (simulated fabric). It covers:
- a 9 → 12 s increase that succeeds, with the resets in the spine stages;
- a 12 → 9 s decrease with leaf-stage resets;
- a partial leaf1-only increase with no reset;
- the mid-rollout expectation, and fail closed when the peer is unreadable;
- rollback after spine-side resets.

**Re-run live (2026-11-30, `milestones/f2-timer-change/`):**
- **Increase 9 → 12 s, job `28b7180c`: SUCCEEDED.**
  - 31 writes, 4 stages.
  - The resets ran from spine1 in batch-2 and from spine2 in batch-3, one at a time and guarded.
  - All 12 session views were Established, configured 12000 / negotiated 12000.
- **Decrease back to 9 s, job `1bcaed17`: SUCCEEDED.**
  - The resets ran from the leaves in the canary and batch-1 stages.
  - All 12 views ended at 9000/9000.
- **Observed directly:** a spine-side reset yields 12 s once both ends run 12 s. FRR 10.4.1 applies `no timers bgp 3 9` / `timers bgp 3 12` without dropping the session (the session stays up until the planned reset).

## Revisit triggers
BFD enabled post-MVP; observed flapping; hardware deployment.
