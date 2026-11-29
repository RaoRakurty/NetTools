# Contract fixtures: docker-sonic-vs 202511 build 1290417

Captured 2026-11-29 from the running `netops360-minimal` Containerlab lab
(Containerlab 0.83.0, kind `sonic-vs`) after `netops lab bootstrap`.

| Field | Value |
|---|---|
| image | `docker-sonic-vs:202511` (image id `sha256:917ac32e2840…`) |
| sonic_version.yml | branch `202511`, build_number `1290417`, commit_id `199608ef8`, asic_type `vs` |
| FRR | 10.4.1, `frr defaults traditional` |
| hosts | `alpine:3.22` (busybox `ip`, `ping`) |

Files are raw command stdout, unmodified. Command per file:

| File | Command (via `docker exec`) |
|---|---|
| sonic_version.yml | `cat /etc/sonic/sonic_version.yml` (leaf1) |
| lanemap.{leaf1,spine1}.ini | `cat /usr/share/sonic/hwsku/lanemap.ini` |
| config_db.leaf1.json | `sonic-cfggen -d --print-data` |
| supervisorctl_status.leaf1.txt | `supervisorctl status` (exit status 3: some programs not running) |
| frr_running_config.{leaf1,spine1}.txt | `vtysh -c 'show running-config'` |
| bgp_summary.spine1.json | `vtysh -c 'show bgp ipv4 unicast summary json'` |
| frr_route.leaf1.*.json | `vtysh -c 'show ip route <prefix> json'` (`absent` = 192.168.99.0/24) |
| kernel_route.leaf1.*.json | `ip -j route show <prefix>` |
| appl_db_route.leaf1.*.txt | `redis-cli -n 0 HGETALL ROUTE_TABLE:<key>` |
| appl_db_port_table.leaf1.Ethernet0.txt | `redis-cli -n 0 HGETALL PORT_TABLE:Ethernet0` |
| asic_db_route_keys.leaf1.txt | `redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*'` |
| ip_j_addr.leaf1.json | `ip -j addr` |
| sha256sum.leaf1.txt | `sha256sum /etc/sonic/config_db.json /etc/frr/frr.conf` |
| ps_args.leaf1.txt | `ps -eo args` (no bgpcfgd/frrcfgd/gnmi) |
| which_gnmi.leaf1.txt | `which gnmi_server telemetry` (empty stdout) + appended `rc=1` line |
| host_ip_o_4_addr.host1.txt | `ip -o -4 addr` (alpine host1) |
| host_ip_4_route.host1.txt | `ip -4 route` (alpine host1) |
| host_ping_ok.host1.txt | `ping -c 3 -W 2 -I 192.168.10.10 192.168.20.10` |
| host_ping_fail.host1.txt | same ping while leaf1 Ethernet0 was shut (bypass test), from evidence bundle 20261129T052248Z-f55fa1da3523 |

Re-capture these when the pinned image changes and keep the old directory.

## Full environment (Slice C), captured 2026-11-29

From the running `netops360-full` lab (2 spines, 3 leaves) after bootstrap, in the
nominal state (all 12 BGP views Established). Same image and build as above.

| File | Command (via `docker exec`) |
|---|---|
| asic_db_route_keys.full.{leaf1,spine1}.txt | `redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*'` |
| asic_db_nexthop_keys.full.{leaf1,spine1}.txt | `redis-cli -n 1 KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP*'` |
| asic_db_hgetall.full.{leaf1,spine1}.json | JSON object mapping every key from the two files above to the unmodified stdout of `redis-cli -n 1 HGETALL <key>` (one JSON file instead of ~20 text files) |
| appl_db_route.full.leaf1.192.168.20.0_24.txt | `redis-cli -n 0 HGETALL ROUTE_TABLE:192.168.20.0/24` |
| frr_route.full.leaf1.192.168.20.0_24.json | `vtysh -c 'show ip route 192.168.20.0/24 json'` |
| kernel_route.full.leaf1.192.168.20.0_24.json | `ip -j route show 192.168.20.0/24` |
| bgp_summary.full.leaf1.json | `vtysh -c 'show bgp ipv4 unicast summary json'` |
| bgp_neighbors.full.leaf1.json | `vtysh -c 'show bgp neighbors json'` (captured 2026-11-29 before the ADR-0015 timers deployment: hold 180000 ms; used for negotiated/configured hold time) |
| ip_route_get.full.leaf2.txt | `ip -j route get 192.168.10.10 from 192.168.20.10 iif Ethernet8` (kernel per-flow ECMP choice) |

Observed ASIC_DB shape (leaf1): each remote-leaf prefix's
`SAI_ROUTE_ENTRY_ATTR_NEXT_HOP_ID` is one shared `SAI_OBJECT_TYPE_NEXT_HOP_GROUP`
(`SAI_NEXT_HOP_GROUP_TYPE_DYNAMIC_UNORDERED_ECMP`) with two
`SAI_OBJECT_TYPE_NEXT_HOP_GROUP_MEMBER` objects (`..._ATTR_NEXT_HOP_GROUP_ID`,
`..._ATTR_NEXT_HOP_ID`, `..._ATTR_WEIGHT 1`) whose `SAI_NEXT_HOP_ATTR_IP` are
10.0.0.0 and 10.0.0.6. Single-path routes point straight at a
`SAI_OBJECT_TYPE_NEXT_HOP`; connected subnets at a router interface; local
addresses at the CPU port. Virtual ASIC: SAI programming only; no hashing or
line-rate meaning.
