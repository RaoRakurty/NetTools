# Slice C milestone evidence: full fabric, ECMP, fault scenarios (sonic-vs 202511/1290417, 2026-11-29)

| Bundle | What it proves |
|---|---|
| `20261129T062121Z-236d5a65f5e7` | Non-disruptive full validation, 50/50: 12 BGP views, all host pairs, routes in FRR/kernel/APPL_DB, ECMP in ASIC_DB (NEXT_HOP_GROUP with 2 members) |
| `20261129T061250Z-7099a63c9fe5` | `validate --with-faults`, 96/96: includes fabric-isolation (both leaf1 uplinks shut, 100% loss, restore, ECMP back) |
| `20261129T060519Z-ae7843867037` | uplink-failure leaf1/spine1 (rerun): leaf converged in 2.6 s, 0/2764 pings lost, restored to 2 paths in 3.1 s |
| `20261129T060835Z-7e44cd9e0f28` | uplink-failure leaf3/spine2: **159.9 s blackhole** for host1↔host3, whose flow hashed onto spine2. The spine kept the session until its 180 s hold timer expired |
| `20261129T061812Z-70b4ac071dcc` | fabric-isolation via pytest |

**Finding:** a SONiC admin-shutdown on a sonic-vs port does not drop carrier on the peer's end of the containerlab veth. The far side detects the failure only when the BGP hold timer expires (FRR traditional default: keepalive 60 s, hold 180 s). This is fixed by intent-driven BGP timers (ADR-0015); measurements after the fix are in `milestones/slice-c-timers/`.
