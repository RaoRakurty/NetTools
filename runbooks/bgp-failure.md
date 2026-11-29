# Runbook: BGP failure

An intended eBGP session is not Established, or FRR reports a peer that intent does not define.

## Symptoms

- `NetOpsBgpNeighborDown` (critical, `netops_bgp_neighbor_up{peer_device!="unexpected"} == 0` for 30 s). Labels: `device`, `peer_device`, `peer`.
- `NetOpsUnexpectedBgpPeer` (warning, 2 m): a second config writer is suspected (ADR-0007).
- `NetOpsValidationFailure{check="bgp"}` (warning, 2 m). Often with `NetOpsInterfaceDownUnexpected` on the same link.
- `netops lab health --env full` prints `[FAIL] bgp-established <device>`.
- An incident keyed `link:<a>-<z>` opens (both ends of one link correlate into one incident).

Fabric facts: full env has 12 device-side views (2 per leaf, 3 per spine), all eBGP on /31 fabric links, timers 3/9 (ADR-0015). List them with `netops intent show --env full`.

## Safe diagnostics

```bash
netops lab health --env full
netops intent show --env full                    # intended sessions, peer IPs, ASNs, ports
netops incidents list --state active
dx leaf1 vtysh -c 'show bgp ipv4 unicast summary json'
dx leaf1 vtysh -c 'show bgp neighbors json'      # state, last reset reason, bgpTimerHoldTimeMsecs (expect 9000)
dx leaf1 vtysh -c 'show running-config'          # neighbor, route-maps, 'timers bgp 3 9'
dx leaf1 redis-cli -n 0 HGETALL 'PORT_TABLE:Ethernet0'    # APPL_DB admin_status / oper_status
dx leaf1 redis-cli -n 4 HGETALL 'PORT|Ethernet0'          # CONFIG_DB admin_status (intent says up)
dx leaf1 redis-cli -n 4 KEYS 'BGP_*'             # must be empty: CONFIG_DB BGP tables are not used
dx leaf1 ip -j addr                              # /31 address present on the uplink
dx leaf1 supervisorctl status                    # bgpd, zebra, fpmsyncd RUNNING
```

Check **both ends** of the link. On sonic-vs, an admin shutdown on one end does not drop carrier on the peer's veth end, so the far side only notices when its hold timer expires.

```bash
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_bgp_neighbor_up == 0'
curl -s -G 127.0.0.1:9090/api/v1/query --data-urlencode 'query=netops_config_drift == 1'
```

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| CONFIG_DB `PORT` `admin_status=down` on one end, intent says up | Out-of-band port shutdown (config drift) | Incident path: `restore-port-admin-state` remediation ([incident-approval-escalation](incident-approval-escalation.md)) |
| Running FRR config lacks an owned neighbor/route-map line | FRR drift | Incident path: `reapply-owned-frr`, or a normal plan |
| Admin up both ends, oper down both ends | Link/carrier failure | Diagnosis is `LINK_FAILURE` and is ESCALATED on purpose; fix the link (redeploy), nothing to configure |
| Config intact, link up, session Idle/Active | Protocol failure | `reset-bgp-session` is the allowlisted action; it is tested on the simulated fabric only (ADR-0016). Treat as escalation |
| `bgpd`/`zebra` not RUNNING | Service fault | [sonic-service-unhealthy](sonic-service-unhealthy.md) |
| Negotiated hold is 180000 ms, not 9000 | Session predates the timer change and was never reset | Plan a change: the planner adds one-at-a-time session resets |
| Session flaps repeatedly, host load high | 9 s hold too tight under CPU contention | Check `make doctor`; relax `bgp.timers` in intent through a reviewed change |
| `NetOpsUnexpectedBgpPeer` or `BGP_*` keys in CONFIG_DB | Second writer | Stop; find who wrote it before changing anything |
| Every session on one device down | Device or services, not BGP | [sonic-service-unhealthy](sonic-service-unhealthy.md) |

## Recovery

1. Let the incident pipeline diagnose first: `netops incidents list --state active`, `netops incidents show <id>`. If a remediation plan was proposed, review and approve it per [incident-approval-escalation](incident-approval-escalation.md).
2. Otherwise converge to intent with a normal change. Target only the affected device(s), and never both uplinks of a leaf or both spines in one step (the planner enforces canary and batching):

   ```bash
   netops plan --env full --target leaf1
   netops diff --plan <plan_id>
   netops approve <plan_id> --digest <digest> --reason "restore BGP leaf1-spine1"
   netops execute <plan_id> --wait
   ```

   An empty plan (0 operations) means configuration already matches intent; the cause is then link, service or protocol state.
3. Dead link or dead node: redeploy and bootstrap ([lab-startup-failure](lab-startup-failure.md) recovery A).
4. Verify: `netops lab health --env full`; `netops validate --suite full --env full`; all views Established with hold 9000 ms.

Do not issue `clear bgp` by hand on more than one session, and never on both uplinks of a leaf. Do not add BGP config through CONFIG_DB: no daemon consumes it in this image, so it would look applied and do nothing.

## Stop / escalation conditions

- Both uplinks of a leaf, or both spines, are affected: the leaf is isolated; no automated action.
- Diagnosis is `LINK_FAILURE`, `DEVICE_UNREACHABLE`, `TELEMETRY_LOSS` or `UNKNOWN` (ADR-0016 refuses these).
- A second writer is suspected.
- The remediation or change job ends `ROLLED_BACK`, `FAILED` or `RECOVERY_REQUIRED`.

## Evidence

- `netops snapshot create --env full` before any change; the plan and job bundles after.
- `netops incidents show <id> --json` (alerts, diagnosis, timings).
- For timing claims, compare with the measured baselines in `artifacts/evidence/milestones/slice-c-timers/README.md` (far-side detection 8.15 to 9.56 s).
- `netops evidence verify <bundle>`.
