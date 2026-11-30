# Real change through the pipeline: BGP hold timer 9 → 12 → 9 s (2026-11-30)

Environment `full-gnmi` (sonic-vs spines, leaf1 and leaf2; leaf3 sonic-vm). Each change went plan → owner approval (audit-flagged self-approval) → worker: locks, prechecks, staged apply, postchecks, stage gates, post-validation. These are the first real non-empty changes since the security review's F2 fix (per-device approved-diff binding).

| Bundle | What it shows |
|---|---|
| `20261130T004343Z-f5a039057fa9` | Plan for 9 → 12 s with the original planner: 4-line FRR delta per switch, resets only from the leaves |
| `20261130T004422Z-b7beda6a…` | **Finding.** Job ROLLED_BACK at the canary leaf1 postcheck `bgp-hold-time`: configured 12000, negotiated 9000 (min with the spines still on 9 s), expected 12000. leaf1 was rolled back and validated; the other 4 switches got 0 writes |
| `20261130T010906Z-cf6d85e884d4` | Plan with the fixed planner: the resets moved to the later end (3 from spine1 in batch-2, 3 from spine2 in batch-3), each 9000 → 12000 |
| `20261130T010933Z-28b7180c…` | Increase SUCCEEDED: 31 writes; afterwards all 12 session views Established at 12000/12000 |
| `20261130T011413Z-acbf823a7c24` | Plan for 12 → 9 s: resets from the leaves (canary + batch-1), 12000 → 9000 |
| `20261130T011442Z-1bcaed17…` | Decrease SUCCEEDED: 31 writes; back to 9000/9000 everywhere |

The intent change used a throwaway local branch. `main` still has 9 s, so the fabric ends where it started. ADR-0015 addendum; drift handling during the rollout: ADR-0016 addendum (PR #9).
