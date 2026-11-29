# Runbook: connectivity failure

Hosts cannot reach each other across the fabric, or a subset of flows is lost.

## Symptoms

- `netops validate --suite full --env full` fails host reachability checks.
- `NetOpsInterfaceDownUnexpected` (critical, `netops_interface_oper_up == 0` for 30 s; labels `device`, `interface`, `link_kind`, `peer_device`).
- `NetOpsBgpNeighborDown`, `NetOpsValidationFailure{check="interfaces"|"routes"}`.
- `NetOpsInterfaceErrors` (warning, more than 0.01 errors/s over 5 m). Counters are kernel netdev stats of the virtual path, not ASIC counters.
- Partial loss only for some host pairs: one ECMP path is a blackhole. Before ADR-0015 this lasted up to 159.9 s; with timers 3/9 the worst measured window is 7.07 s.

## Safe diagnostics

Addresses and ports come from `netops intent show --env full` (hosts sit in 192.168.10/20/30.0/24 behind leaf1/2/3 on `Ethernet8`).

```bash
netops lab status --env full
netops lab health --env full
netops validate --suite full --env full          # non-disruptive; does NOT run the bypass test

# From the host: the default route must point at the leaf, never at the management network
docker exec clab-netops360-full-host1 ip -4 route
docker exec clab-netops360-full-host1 ip -o -4 addr
docker exec clab-netops360-full-host1 ping -c 3 -W 1 -I 192.168.10.10 192.168.10.1    # own gateway
docker exec clab-netops360-full-host1 ping -c 3 -W 1 -I 192.168.10.10 192.168.20.10   # remote host

# On the leaf
dx leaf1 redis-cli -n 0 HGETALL 'PORT_TABLE:Ethernet8'     # host port oper/admin status
dx leaf1 ip -j addr
dx leaf1 ip -j -s link                                     # rx/tx errors and drops
dx leaf1 vtysh -c 'show ip route 192.168.20.0/24 json'
dx leaf1 ip -j route get 192.168.20.10 from 192.168.10.10 iif Ethernet8   # which ECMP member this flow takes
```

Always ping with `-I <fabric source address>`; a ping that leaves through the management interface proves nothing (threat T17).

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Host cannot ping its own gateway | Host link or leaf host port down, or host addressing wrong | Check `PORT_TABLE:Ethernet8`; drift → remediation/plan; dead link → redeploy |
| Gateway reachable, remote subnet route missing | Routing | [route-missing](route-missing.md) |
| Routes present, some host pairs fail, others work | One ECMP path blackholed (far side has not detected a failure) | Find the down session: [bgp-failure](bgp-failure.md). Expect self-healing within the 9 s hold |
| Loss on every pair through one leaf | Both uplinks of that leaf down (isolation) | Escalate; do not automate |
| Host default route via 172.30.100.x | Management bypass: the host was misconfigured or redeployed without its exec config | Redeploy lab; the result of any earlier ping test is invalid |
| All checks pass, alert still open | Stale view | [stale-telemetry](stale-telemetry.md) |
| Errors rising on one interface, no loss | Virtual-path noise or host CPU pressure | `make doctor`; observe; no hardware conclusion can be drawn |

## Recovery

1. Interface administratively down against intent: use the incident's `restore-port-admin-state` plan if one was proposed ([incident-approval-escalation](incident-approval-escalation.md)), or:

   ```bash
   netops plan --env full --target leaf1
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "restore Ethernet8 admin state"
   netops execute <plan_id> --wait
   ```

2. Carrier lost on a veth (admin up, oper down on both ends), or host container broken: redeploy and bootstrap ([lab-startup-failure](lab-startup-failure.md) recovery A). There is no supported single-link repair.
3. Verify: `netops validate --suite full --env full`. For a formal proof that the data plane cannot leak through management, the disruptive but self-restoring bypass test is `netops lab validate --env full --with-faults`; ask first, it shuts uplinks.

Do not bring ports up with `config interface startup` by hand: that is an unreviewed write outside the pipeline and it leaves no backup, lock or evidence.

## Stop / escalation conditions

- A leaf is fully isolated, or both spines are impaired.
- Loss persists with every layer of routing correct and all ports oper up (suspect the host kernel/veth layer shared with EVE-NG; needs the host owner).
- Diagnosis class is `LINK_FAILURE` or `UNKNOWN`.
- You are asked to prove throughput, QoS or loss rates: virtual results cannot support those claims.

## Evidence

- Validation bundle showing the failing pairs; `netops snapshot create --env full`.
- Host-side `ip -4 route` and the `-I` pings, plus `ip -j route get` for the affected flow.
- Scenario baselines for comparison: `artifacts/evidence/milestones/slice-c/` and `slice-c-timers/`.
- `netops evidence verify <bundle>`.
