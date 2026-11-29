# Slice D milestone evidence: plan / approve / canary / rollback (2026-11-29, sonic-vs 202511/1290417)

| Bundle | What it proves |
|---|---|
| `20261129T064650Z-68b0657c…` | **Canary blocks the rest.** Postcheck failure injected on canary leaf1 led to GCU rollback plus compensating FRR (`no timers bgp 3 9`) and sessions reset back to 180 s, ending ROLLED_BACK (rollback validation 53/54, the one failure being the injected one). leaf2, leaf3, spine1, spine2: **0 writes** |
| `20261129T064851Z-5d734995…` | **Stale plan rejection.** After approval, an out-of-band FRR change on leaf2 gave PRECHECKING → STALE with 0 writes |
| `20261129T064954Z-bbd279a0…` | **Recovery.** Injected postcheck failure plus rollback failure gave ROLLING_BACK → RECOVERY_REQUIRED (exit 5); locks held for the operator |
| `20261129T065544Z-3d7c55df…` | **Deploy ADR-0015 timers** via API (202) and worker: canary leaf2, then leaf1/leaf3, spine1, spine2. Sessions reset one at a time (each re-established in about 2.1 s); 191/191 checks; all 12 views negotiated hold 9000 ms |
| `20261129T065912Z-bfc8d6e9…` | **No-op second apply:** 0 operations, no approval needed, 0 writes |
| `20261129T070027Z-e2df57f56ad4` | `validate --suite change`: 50/50 post-change |

All approvals were self-approvals under the lab profile (single engineer), and each is audit-flagged `[AUDIT FLAG: SELF-APPROVAL]`.
