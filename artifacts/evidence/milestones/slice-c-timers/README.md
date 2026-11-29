# Uplink failure after the ADR-0015 BGP timers (3/9)

| Scenario | Far-side (spine) detection, before → after | Worst blackhole, before → after |
|---|---|---|
| leaf3/spine2 (`20261129T070123Z-93ca80fcf68a`) | 160.6 s → **8.15 s** | 159.9 s → **7.07 s** (31 pings at 0.2 s) |
| leaf1/spine1 (`20261129T070305Z-27750b0c1630`) | 125.6 s → **9.56 s** | none → none (flows hashed via spine2) |

"Before" bundles: `../slice-c/`. The leaf-side convergence (about 2.6 s) didn't change. The improvement is entirely on the side that can't see the link go down.
