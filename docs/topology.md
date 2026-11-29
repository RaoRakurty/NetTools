# NetOps360 topology guide

A layered walkthrough of the lab, written for **training** and for **explaining the design in interviews**. Each layer answers "what is it?" and "why is it built this way?".

Legend used throughout:
- **[INTENDED]**: comes from `intent/` (the design).
- **[OBSERVED]**: seen on the running lab, with an evidence path.
- **[LIMITATION]**: an honest boundary of the virtual platform.

All values are generated from `intent/fabric.yml`. If this document and the intent disagree, the intent wins, and this doc is out of date.

---

## Layer 0: where everything runs

All network devices run as containers on **one server**: an EVE-NG Pro host (4 cores, 31 GiB RAM). Containerlab wires them together with veth pairs.

```mermaid
flowchart TB
  subgraph HOST["EVE-NG host (Ubuntu 22.04, kernel 6.7.5-eveng) — 192.168.2.238 on pnet0"]
    direction TB
    subgraph DOCKER["Docker Engine 29.10 (ip-forward-no-drop=true)"]
      MGMT[["netops360-mgmt bridge<br/>172.30.100.0/24"]]
      S1[spine1<br/>docker-sonic-vs]:::sw
      S2[spine2<br/>docker-sonic-vs]:::sw
      L1[leaf1]:::sw
      L2[leaf2]:::sw
      L3[leaf3]:::sw
      H1[host1<br/>alpine]:::host
      H2[host2]:::host
      H3[host3]:::host
    end
    EVE[["EVE-NG pnet0..9 bridges<br/>(untouched)"]]
    CLAB{{containerlab 0.83<br/>creates veth links}}
  end
  MGMT --- S1 & S2 & L1 & L2 & L3 & H1 & H2 & H3
  CLAB -.wires.- S1 & L1
  classDef sw fill:#dbeafe,stroke:#1e40af
  classDef host fill:#dcfce7,stroke:#166534
```

**Why this way**
- **Containers, not VMs.** sonic-vs runs as a container at roughly 150–300 MB per switch. Five sonic-vm VMs would need about 10 vCPUs on a 4-core box (ADR-0002).
- **Docker coexisting with EVE-NG.** Docker normally sets the kernel FORWARD policy to DROP, which could break EVE-NG's bridged labs. We set `ip-forward-no-drop: true` and captured before/after firewall state. **[OBSERVED]** FORWARD stays ACCEPT, and Docker's DROP rule only matches `-o docker0` (`artifacts/evidence/host-baseline/`).

---

## Layer 1: physical cabling (full topology)

Each leaf connects to **both** spines (six fabric links). Each leaf connects to one host (three access links).

```mermaid
flowchart TB
  S1["spine1<br/>AS 65000<br/>lo 10.255.0.1"]:::sp
  S2["spine2<br/>AS 65000<br/>lo 10.255.0.2"]:::sp
  L1["leaf1<br/>AS 65001<br/>lo 10.255.0.11"]:::lf
  L2["leaf2<br/>AS 65002<br/>lo 10.255.0.12"]:::lf
  L3["leaf3<br/>AS 65003<br/>lo 10.255.0.13"]:::lf
  H1["host1<br/>192.168.10.10"]:::h
  H2["host2<br/>192.168.20.10"]:::h
  H3["host3<br/>192.168.30.10"]:::h
  S1 ---|"Et0 ↔ Et0<br/>10.0.0.0/31"| L1
  S1 ---|"Et4 ↔ Et0<br/>10.0.0.2/31"| L2
  S1 ---|"Et8 ↔ Et0<br/>10.0.0.4/31"| L3
  S2 ---|"Et0 ↔ Et4<br/>10.0.0.6/31"| L1
  S2 ---|"Et4 ↔ Et4<br/>10.0.0.8/31"| L2
  S2 ---|"Et8 ↔ Et4<br/>10.0.0.10/31"| L3
  L1 ---|"Et8 ↔ eth1<br/>192.168.10.0/24"| H1
  L2 ---|"Et8 ↔ eth1<br/>192.168.20.0/24"| H2
  L3 ---|"Et8 ↔ eth1<br/>192.168.30.0/24"| H3
  classDef sp fill:#fde68a,stroke:#92400e
  classDef lf fill:#dbeafe,stroke:#1e40af
  classDef h fill:#dcfce7,stroke:#166534
```

### Port naming: SONiC vs Containerlab
SONiC calls front-panel ports `Ethernet0, Ethernet4, Ethernet8…`. That's a step of 4, because each port nominally uses 4 SerDes lanes. Containerlab names the container interfaces `eth1, eth2, …`, with `eth0` reserved for management.

| Containerlab | SONiC | Lanes (HWSKU Force10-S6000) |
|---|---|---|
| eth0 | (management) | — |
| eth1 | Ethernet0 | 25,26,27,28 |
| eth2 | Ethernet4 | 29,30,31,32 |
| eth3 | Ethernet8 | 33,34,35,36 |

**[OBSERVED]** `/usr/share/sonic/hwsku/lanemap.ini` contains `eth1:25,26,27,28`, and CONFIG_DB `PORT|Ethernet0` has `lanes=25,26,27,28`. A probe link between `sa:eth2` and `sb:eth3` came up between Ethernet4 and Ethernet8 (`artifacts/evidence/probe-2026-11-29/facts-sa.txt`, `cli.txt`). The intent uses only SONiC names; the `ethN` names are derived in one function (`src/netops360/domain/ports.py`).

**Interview point:** "Why does the topology file say eth1 when the switch says Ethernet0?" Containerlab sees Linux interfaces. SONiC builds its port table from a lane map that ties each Linux interface to a set of lanes, and from there to a front-panel name.

---

## Layer 2: IP addressing plan

| Purpose | Range | Rule |
|---|---|---|
| Management | 172.30.100.0/24 | switches .11/.12 (spines), .21–.23 (leaves); hosts .31–.33 |
| Loopbacks / router-IDs | 10.255.0.0/24 (/32 each) | spines .1–.2, leaves .11–.13 |
| Fabric point-to-point | 10.0.0.0/24 carved into /31s | spine takes the even address, leaf the odd |
| Host subnets | 192.168.{10,20,30}.0/24 | leaf .1 = gateway, host .10 |

**Why /31 on fabric links?** RFC 3021 point-to-point links waste no addresses on network or broadcast IDs. Two addresses per link, and that's all a router-to-router link needs.

**Why is the management subnet never advertised?** If 172.30.100.0/24 entered BGP, data-plane tests could "succeed" over the management network instead of through the fabric. The schema rejects any export policy that would permit it (`MGMT_LEAK`).

---

## Layer 3: BGP design

```mermaid
flowchart LR
  subgraph AS65000["AS 65000 (spines share one ASN)"]
    S1[spine1]
    S2[spine2]
  end
  L1["leaf1<br/>AS 65001"] <-->|eBGP| S1
  L1 <-->|eBGP| S2
  L2["leaf2<br/>AS 65002"] <-->|eBGP| S1
  L2 <-->|eBGP| S2
  L3["leaf3<br/>AS 65003"] <-->|eBGP| S1
  L3 <-->|eBGP| S2
```

- **Sessions:** 6 links give 6 eBGP sessions, which is **12 device-side neighbor views** (each session counted from both ends). The minimal topology has 2 sessions, so 4 views.
- **Sessions are derived, never typed.** The intent declares links. The generator derives each neighbor (peer IP = the other end of the /31, peer ASN = the other device's ASN). An asymmetric session can't be expressed at all.

### Why the spines share AS 65000 (classic interview question)
1. **ECMP without extra knobs.** leaf1 learns leaf3's loopback from spine1 *and* spine2, both with AS_PATH `65000 65003`. FRR treats eBGP paths "from neighbours in the same AS" as equal for multipath, with no `multipath-relax` needed. **[OBSERVED]** In the probe, two sessions to AS 65000 produced two `multipath` paths in FRR, a two-nexthop kernel route, a two-entry APPL_DB route and an ASIC_DB next-hop group (`bgp-test-2.txt`).
2. **Spines can't become transit for each other.** A path like spine1 → leaf1 → spine2 would carry 65000 in the AS_PATH when it reaches spine2. Default BGP loop prevention drops it, so leaf-to-leaf traffic never takes a spine-leaf-spine detour.
3. **We never use `allowas-in` or `as-override`.** The schema rejects them. They would disable exactly the loop prevention described in point 2.

### Route propagation example: how host1 reaches host3
```mermaid
sequenceDiagram
  participant L3 as leaf3 (65003)
  participant S1 as spine1 (65000)
  participant S2 as spine2 (65000)
  participant L1 as leaf1 (65001)
  L3->>S1: 192.168.30.0/24  AS_PATH [65003]
  L3->>S2: 192.168.30.0/24  AS_PATH [65003]
  S1->>L1: 192.168.30.0/24  AS_PATH [65000 65003]
  S2->>L1: 192.168.30.0/24  AS_PATH [65000 65003]
  Note over L1: Equal paths, same neighbour AS → ECMP<br/>next hops 10.0.0.0 (spine1) and 10.0.0.6 (spine2)
```

### Routing policy (`intent/policies.yml`)
- **Export allows only:** loopbacks (10.255.0.0/24, /32 exactly) and host subnets (192.168.{10,20,30}.0/24 exactly).
- **Explicit denies:** management 172.30.100.0/24, the default route, and fabric /31s (they are connected on both ends, so nobody needs them).
- **Default:** deny.
- FRR runs with `bgp ebgp-requires-policy` **on**. **[OBSERVED]** It is the default under `frr defaults traditional`. A session without a policy exchanges nothing, so a missing policy fails closed.

---

## Layer 4: management network and bypass prevention

```mermaid
flowchart LR
  subgraph host1
    E0a["eth0 172.30.100.31<br/>(connected route only)"]
    E1a["eth1 192.168.10.10<br/>default via 192.168.10.1"]
  end
  E0a --- MG[[mgmt bridge]]
  E1a --- L1[leaf1 Ethernet8] --> FAB((SONiC fabric)) --> L2[leaf2] --> host2
  MG -. "NOT a path to 192.168.20.0/24" .- host2
```

Containerlab gives every node, hosts included, a management interface on the same Docker bridge. If host1 kept a default route via eth0, a ping to host2 might never touch SONiC. To prevent that:
1. Hosts get their default route **via the leaf on eth1**. Only the connected management /24 remains on eth0.
2. The management subnet is never advertised into BGP (Layer 2).
3. A **negative test** proves it: shut leaf1's uplink, and host1 → host2 must **fail**. Restore it, and the ping must pass. If the ping still worked with the uplink down, the test path would be bypassing the fabric.

---

## Layer 5: inside one SONiC switch

```mermaid
flowchart TB
  subgraph Writers["Who writes config (single writer per domain — ADR-0007/0008)"]
    GCU["netops360 → GCU<br/>config apply-patch"]
    VTY["netops360 → vtysh<br/>(FRR native)"]
  end
  GCU --> CDB[(CONFIG_DB<br/>redis db4)]
  CDB --> MGRS["cfgmgr daemons<br/>portmgrd · intfmgrd · …"]
  MGRS --> ADB[(APPL_DB<br/>db0)]
  VTY --> FRR["FRR bgpd → zebra"]
  FRR -->|FPM| FPMS[fpmsyncd] --> ADB
  FRR -->|netlink| KRN["Linux kernel<br/>routes / nexthops"]
  ADB --> ORCH[orchagent] --> ASDB[(ASIC_DB<br/>db1)]
  ASDB --> SYNCD["syncd + SAI"] --> VSLIB["vslib (virtual ASIC)<br/>tap ↔ veth forwarding"]
  ORCH --> SDB[(STATE_DB<br/>db6)]
  VSLIB --> KRN
```

The eight "states" we keep distinct, and how each is read:

| # | State | Read with | Example drift it catches |
|---|---|---|---|
| 1 | Git intent | `intent/` | — |
| 2 | Generated candidate | `artifacts/generated/<env>/` | stale generation (`netops generate --check`) |
| 3 | Running CONFIG_DB | `sonic-cfggen -d --print-data` | manual CLI change |
| 4 | Persisted startup | `/etc/sonic/config_db.json`, `/etc/frr/frr.conf` digests | change not saved |
| 5 | FRR effective | `vtysh -c 'show running-config'`, `show bgp … json` | session down, policy missing |
| 6 | Application state | APPL_DB `ROUTE_TABLE`, `INTF_TABLE` | route not handed to orchagent |
| 7 | Forwarding programming | ASIC_DB route / next-hop-group objects, kernel `ip route` | orchagent failure |
| 8 | Measured data plane | host-to-host ping from host namespaces | blackhole despite "good" config |

**[LIMITATION]** On sonic-vs, step 7 is a *virtual* ASIC: the Linux kernel forwards packets. ASIC_DB proves that orchagent and SAI did their job. It proves nothing about hardware hashing, line rate, or buffers.

**[OBSERVED] quirks of this image** (see ADR-0007/0008):
- There's no bgpcfgd or frrcfgd, so CONFIG_DB BGP tables would be inert. We configure FRR directly.
- The image hard-codes `switch_type=switch`, which its own YANG rejects. One GCU normalization patch at bootstrap fixes that.
- There's no `sudo`, so several `show` commands break. We read Redis (read-only), vtysh JSON and `ip -j` instead.
- `docker restart` kills a node. Recovery is redeploy plus an idempotent re-apply.

---

## Layer 6: the minimal topology (Slice B)

```mermaid
flowchart TB
  S1["spine1 AS65000<br/>10.255.0.1"]
  L1["leaf1 AS65001<br/>10.255.0.11"]
  L2["leaf2 AS65002<br/>10.255.0.12"]
  H1["host1 192.168.10.10"]
  H2["host2 192.168.20.10"]
  S1 ---|"Et0↔Et0 10.0.0.0/31"| L1
  S1 ---|"Et4↔Et0 10.0.0.2/31"| L2
  L1 ---|Et8↔eth1| H1
  L2 ---|Et8↔eth1| H2
```
There are 2 sessions (4 neighbor views) and no redundancy, which is exactly why the bypass negative test is clean here: shutting leaf1's single uplink must isolate host1.

---

## Layer 7: expected failure behaviour (full topology)

| Event | Expected | How we prove it |
|---|---|---|
| leaf1–spine1 link down | leaf1 keeps reaching everything via spine2. ECMP for remote prefixes drops from 2 paths to 1 | before/after route path counts; host pings keep passing. **[OBSERVED]** leaf converged in 2.6 s in all 4 views and restored to 2 paths in 3.1–4.5 s. **But** the *spine* kept the session until its 180 s hold timer expired, so flows hashed onto it were blackholed for up to 159.9 s. Fixed by ADR-0015 timers (see below) |
| spine1 down | All leaves converge onto spine2 | 6 → 3 established sessions; pings pass |
| leaf1 both uplinks down | host1 isolated (correct, no bypass) | ping fails, as the negative test shows |
| Policy removed on one session | `ebgp-requires-policy` blocks routes on that session; the other spine still carries traffic | PfxRcd = 0 on that session; drift detector flags the missing route-map |

Measured convergence and detection times are recorded in evidence bundles (`artifacts/evidence/milestones/slice-c/`). We don't quote target numbers before measuring them.

### The hold-timer lesson (great interview story)
On sonic-vs, `config interface shutdown` takes the SONiC port down, but the peer's end of the containerlab veth keeps carrier. The leaf noticed immediately. The spine only noticed when BGP keepalives stopped and the hold timer ran out:
- FRR's default hold timer is 180 s. Spine detection was measured at 125–165 s.
- Remote leaves kept ECMP-hashing some flows onto that spine, so those flows died while others (hashed to the other spine) were fine.
- The fix is in intent: `timers bgp 3 9` (ADR-0015), rolled out through the plan/approve/canary pipeline with one session reset at a time.

The general lesson: "the link is down" is only true from one side. Hold timers (or BFD) exist for the side that can't see it.

---

## Interview cheat sheet

1. **Why leaf-spine?** Every leaf is two hops from every other leaf, so latency is predictable. You scale by adding spines (bandwidth) or leaves (ports), and ECMP gives equal-cost multipathing everywhere.
2. **Why eBGP in the underlay, not OSPF?** One protocol, per-device policy control, clean failure domains, and it's the RFC 7938 pattern used by large data centres.
3. **Why do the leaves each get their own ASN?** It gives clear AS_PATH loop prevention between leaves, makes per-leaf path visibility obvious, and avoids `allowas-in`.
4. **Single source of truth?** One intent tree. Inventory, topology, configs, test expectations and telemetry targets are all generated and hash-manifested. Asymmetric BGP isn't expressible.
5. **How do you know a test didn't bypass the fabric?** The negative test: cut the uplink, and the ping must fail.
6. **What can't a virtual switch tell you?** ASIC hashing, buffers, QoS/PFC, optics, line rate, platform sensors.
7. **What's the difference between CONFIG_DB and what's really programmed?** CONFIG_DB is desired config. APPL_DB, ASIC_DB, the kernel and pings are progressively stronger evidence of effect. This image had a perfect example: BGP tables in CONFIG_DB would have been silently ignored.
