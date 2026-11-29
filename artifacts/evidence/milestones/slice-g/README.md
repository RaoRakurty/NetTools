# Slice G milestone evidence: alerts, incidents, controlled remediation (2026-11-29)

| Bundle | What it proves |
|---|---|
| `20261129T081032Z-49eb0908df90` | Webhook dedup/replay/out-of-order matrix: 14 real Alertmanager deliveries gave 10 new_firing and 10 resolved; replayed body → `replay`; re-grouped duplicates → `duplicate`; resolved-first → `resolved_without_firing`; no token 401, wrong role 403, bad schema 422 |
| `20261129T082608Z-38226d99d66c` | Restart durability: API restarted with an incident OPEN; state, alerts, events and transitions identical afterwards |
| `20261129T080816Z-762878ad…` | Fencing: with the remediation job holding leaf1 (token 27), a concurrent change job ended `ACQUIRING_LOCKS → FAILED lock unavailable` |
| `20261129T080526Z-41d6f33d7170` | `config-drift-port` drill: alert 50.6 s → incident 65.7 s → CONFIG_DRIFT diagnosis → plan 89.1 s → approved → executed → RESOLVED 215.3 s → CLOSED; no forced restore needed |
| `20261129T080754Z-40246084…` | The remediation job itself: `restore-port-admin-state`, 93/93 checks |
| `20261129T081059Z-ccec507e6cec` | `frr-drift` drill: `reapply-owned-frr` approved and executed via CLI |
| `20261129T081750Z-07a64a896c61` | `link-carrier-loss`: LINK_FAILURE → **ESCALATED**, no plan, nothing written (correct refusal) |
| `20261129T082621Z-ca993eb5788f` | Final full validation 50/50, drift 0 |
