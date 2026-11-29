# Runbook: route missing

A prefix that intent expects (a loopback or a host subnet) is absent, or has fewer ECMP paths than expected, in one of the layers FRR → kernel → APPL_DB → ASIC_DB.

## Symptoms

- `NetOpsValidationFailure{check="routes"}` (warning, `netops_validation_success == 0` for 2 m).
- `netops validate --suite full --env full` fails a route or ECMP check for a device.
- Host-to-host pings fail or only some flows fail (one ECMP path missing).
- Often secondary to `NetOpsBgpNeighborDown` or `NetOpsInterfaceDownUnexpected`. Treat those first.
- No dedicated "route missing" alert exists; `netops_route_count{protocol="bgp"}` dropping is the metric signal.

## Safe diagnostics

Expected routes and next hops are in `artifacts/generated/<env>/validation/expectations.json` (derived from intent; do not edit).

Walk the layers for one prefix, for example leaf2's host subnet seen from leaf1:

```bash
P=192.168.20.0/24
dx leaf1 vtysh -c "show ip route $P json"              # FRR RIB: protocol bgp, selected, next hops
dx leaf1 vtysh -c 'show bgp ipv4 unicast summary json'  # are both uplink sessions Established, pfxRcd > 0?
dx leaf1 ip -j route show $P                            # kernel FIB
dx leaf1 redis-cli -n 0 HGETALL "ROUTE_TABLE:$P"        # APPL_DB (a /32 key drops the '/32')
dx leaf1 redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*'       # ASIC_DB route entries
dx leaf1 redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP_GROUP*'     # ECMP group and members
dx leaf1 supervisorctl status                           # fpmsyncd, orchagent, syncd RUNNING
```

Then the origin and the transit:

```bash
dx leaf2 vtysh -c 'show running-config'      # 'network' statement and FABRIC-EXPORT route-map/prefix-lists
dx leaf2 ip -j addr                          # is the host-facing interface up with its address?
dx spine1 vtysh -c "show ip route $P json"   # does each spine have it?
netops validate --suite full --env full      # authoritative, non-disruptive, writes a bundle
```

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Missing in FRR on the receiver, a session is down | BGP problem | [bgp-failure](bgp-failure.md) |
| Sessions up, prefix not received from any spine | Origin does not advertise it: interface down, or owned `network`/route-map/prefix-list line missing | Check origin running config; drift → plan or `reapply-owned-frr` remediation |
| In FRR on spines, filtered on the receiver | Import policy changed (`ebgp-requires-policy` is on, so a missing route-map drops everything) | FRR drift → plan |
| In FRR, missing in kernel | zebra not installing | Service fault: [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| In kernel, missing in APPL_DB | `fpmsyncd` not syncing | Service fault |
| In APPL_DB, missing in ASIC_DB | `orchagent`/`syncd` not programming | Service fault; redeploy |
| Present with 1 next hop, 2 expected | One uplink or one spine path down | [bgp-failure](bgp-failure.md) for the missing path |
| All four layers correct, pings still fail | Not a routing problem | [connectivity-failure](connectivity-failure.md) |
| Management subnet (172.30.100.0/24) appears in BGP | Intent violation `MGMT_LEAK` or out-of-band config | Stop and escalate |

## Recovery

1. If configuration drifted, converge through the pipeline, one device at a time:

   ```bash
   netops plan --env full --target leaf2
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "restore advertisement of 192.168.20.0/24"
   netops execute <plan_id> --wait
   ```

   If an incident already holds a proposed `reapply-owned-frr` plan, use it instead ([incident-approval-escalation](incident-approval-escalation.md)).
2. If the plan is empty and the route is still missing between layers, it is a service fault: redeploy and bootstrap ([lab-startup-failure](lab-startup-failure.md) recovery A).
3. Verify with `netops validate --suite full --env full`: routes in FRR, kernel and APPL_DB, and ECMP in ASIC_DB (`NEXT_HOP_GROUP` with 2 members) must pass.

Never add a route by writing APPL_DB or ASIC_DB, and never add a static route on a switch to mask the gap.

## Stop / escalation conditions

- The route is missing on more than one receiver and the origin's config matches intent (suspect the spines; both spines must not be changed together).
- Layers disagree after a clean redeploy.
- The fix would need a change to `intent/policies.yml` (that is a reviewed intent change, not a runbook action).

## Evidence

- The four-layer outputs above for the affected prefix, on receiver, origin and one spine.
- `netops snapshot create --env full` before, the plan/job bundle, and `netops validate --suite change --env full --before <snapshot_id> --plan <plan_id>` after.
- `netops evidence verify <bundle>`.
