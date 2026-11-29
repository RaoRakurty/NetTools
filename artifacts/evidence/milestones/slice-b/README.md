# Slice B milestone evidence (sonic-vs 202511 / build 1290417, 2026-11-29)

| Bundle | What it proves |
|---|---|
| `20261129T052750Z-9a3299b1fb41` | Fail-closed: the first bring-up aborted (redis not ready) instead of writing blind. The readiness gate was moved ahead of discovery afterwards. |
| `20261129T053100Z-6d72a3ba8995` | Fresh bootstrap: readiness → bgpd → GCU switch_type normalization → CONFIG_DB patch → FRR apply → save → verify. |
| `20261129T053255Z-b930b88a1bc1` | Idempotency: the second run produced an empty diff and wrote nothing. |
| `20261129T053334Z-4cf56231eecf` | Slice B gate: 31/31 live checks, including build identity, interface mapping, 4 BGP views, routes in FRR/kernel/APPL_DB/ASIC_DB, host1↔host2 ping, and the management-bypass negative test. |

Verify any bundle with `netops evidence verify <path>`.
