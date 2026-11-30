# Research sources

All retrieved **2026-11-29**. Confidence labels:
- **VERIFIED**: read in the primary source text.
- **INFERRED**: a logical consequence of verified text, not stated outright.
- **UNVERIFIED**: no source confirms it.

SONiC internals are from the `master` branch unless a branch is named. Release branches may differ, so each fact must be re-checked on the pinned image (Slice B) before an ADR relying on it is Accepted.

## 1. Containerlab

| Fact | Confidence | Source |
|---|---|---|
| Latest release v0.83.0 (2026-11-07). Installed here, commit `fb20edd45` | VERIFIED + observed | https://github.com/srl-labs/containerlab/releases/latest |
| `sonic-vs`: eth0 = mgmt; `eth1`→`Ethernet0`, `eth2`→`Ethernet4`, … (step 4); data-port IPs are set manually | VERIFIED (docs + `nodes/sonic/sonic.go`) | https://containerlab.dev/manual/kinds/sonic-vs/ , https://raw.githubusercontent.com/srl-labs/containerlab/main/nodes/sonic/sonic.go |
| `sonic-vs`: no startup-config or save support. Entrypoint is `/bin/bash`; PostDeploy runs `supervisord` and `supervisorctl start bgpd` | VERIFIED | same |
| `sonic-vs` image from the SONiC Azure pipeline, `vs` platform, `target/docker-sonic-vs.gz` | VERIFIED | https://containerlab.dev/manual/kinds/sonic-vs/ |
| `sonic-vm`: vrnetlab-built from `target/sonic-vs.img.gz`; same port mapping; supports `config_db.json` startup-config and `containerlab save`; `exec` runs in the launcher, not the guest | VERIFIED | https://containerlab.dev/manual/kinds/sonic-vm/ |
| Binary installed SUID; privileged ops need `clab_admins` membership (root-equivalent) | VERIFIED + observed (`-rwsr-xr-x`, group `clab_admins` gid 997) | https://containerlab.dev/install/ |
| `start.sh` copies `/var/sonic/config_db.json` → `/etc/sonic/config_db.json` if present, so a bind mount might act as startup config | INFERRED, untested | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/platform/vs/docker-sonic-vs/start.sh |

**Conflict:** default credentials. Containerlab `sonic-vm` says `admin:admin`; sonic-buildimage `rules/config` says `admin:YourPaSsWoRd`. Resolve on the image.

## 2. SONiC image artifacts

| Fact | Confidence | Source |
|---|---|---|
| VS pipeline branches: master, 202611, 202605, 202511, 202505, 202411, 202405 | VERIFIED | https://sonic-build.azurewebsites.net/ui/sonic/pipelines |
| Artifact URL: `…/api/sonic/artifacts?branchName=<b>&platform=vs&target=target/docker-sonic-vs.gz` (302 to Azure). `platformName=` is wrong | VERIFIED | https://sonic-build.azurewebsites.net/api/sonic/artifacts?branchName=202511&platform=vs&target=target/docker-sonic-vs.gz |
| 202511 resolves to Azure build **1290417**, artifact `sonic-buildimage.vs` (base64 path decoded) | Observed 2026-11-29 | redirect `Location` header |
| 202411 artifacts returned HTTP 500 today | Observed | — |
| Official registry image | UNVERIFIED (none found) | — |
| Whether 202611 is a declared stable release | UNVERIFIED | https://api.github.com/repos/sonic-net/sonic-buildimage/branches |

## 3. Routing config mode and BGP ownership

| Fact | Confidence | Source |
|---|---|---|
| `docker_routing_config_mode` ∈ {separated, unified, split, split-unified}. The first two render FRR config from ConfigDB; split modes leave FRR files user-owned | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/src/sonic-yang-models/yang-models/sonic-device_metadata.yang |
| **Conflict:** YANG `default "unified"`, but `docker_init.sh` treats unset as `separated` | VERIFIED (both) | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/dockers/docker-fpm-frr/docker_init.sh |
| docker-sonic-vs `init_cfg.json.j2` does not set the mode, so it effectively runs `separated` + bgpcfgd | VERIFIED template, INFERRED behaviour | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/platform/vs/docker-sonic-vs/init_cfg.json.j2 |
| `frrcfgd` runs instead of `bgpcfgd` only when `DEVICE_METADATA|localhost|frr_mgmt_framework_config == "true"` | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/dockers/docker-fpm-frr/frr/supervisord/supervisord.conf.common.j2 |
| frrcfgd tables: BGP_GLOBALS, BGP_GLOBALS_AF, BGP_NEIGHBOR, BGP_NEIGHBOR_AF, BGP_PEER_GROUP(_AF), ROUTE_MAP, ROUTE_REDISTRIBUTE, PREFIX_SET, PREFIX, COMMUNITY_SET, AS_PATH_SET, … | VERIFIED | https://raw.githubusercontent.com/sonic-net/SONiC/master/doc/mgmt/SONiC_Design_Doc_Unified_FRR_Mgmt_Interface.md |
| bgpcfgd is template-driven (managers: bgp, prefix_list, rm, static_rt, allow_list, bbr, …) | VERIFIED file list; table coverage INFERRED | https://api.github.com/repos/sonic-net/sonic-buildimage/contents/src/sonic-bgpcfgd/bgpcfgd |

## 4. Generic Config Updater (GCU) and config commands

| Fact | Confidence | Source |
|---|---|---|
| `config apply-patch <file> [--dry-run] [--verbose]`, `config checkpoint <name>`, `config rollback <name>` | VERIFIED | https://raw.githubusercontent.com/sonic-net/SONiC/master/doc/config-generic-update-rollback/SONiC_Generic_Config_Update_and_Rollback_Design.md |
| Result validated against SONiC YANG; on failure, **no automatic action**; one session at a time | VERIFIED | same |
| GCU works inside docker-sonic-vs (supervisord, not systemd) | **UNVERIFIED**, test in Slice B | — |
| `config save` writes `/etc/sonic/config_db.json`; `config load` merges; `config reload` stops/starts services via systemctl | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-utilities/master/doc/Command-Reference.md |
| `config reload` is likely unusable in docker-sonic-vs (no systemd) | INFERRED | — |

## 4a. VS `switch_type` vs GCU (Fable source review, pinned submodules)

| Fact | Confidence | Source |
|---|---|---|
| YANG `switch_type` pattern `chassis-packet\|fabric\|npu\|voq\|dpu\|dummy-sup` on 202511 and master; "switch" never allowed | VERIFIED | https://github.com/sonic-net/sonic-buildimage/blob/202511/src/sonic-yang-models/yang-models/sonic-device_metadata.yang#L195 ; PRs #10006, #17311, #22878 |
| VS `start.sh` hard-codes `SWITCH_TYPE=switch` (PR #15695) and regenerates `init_cfg.json` each start | VERIFIED + observed | https://github.com/sonic-net/sonic-buildimage/blob/199608ef8/platform/vs/docker-sonic-vs/start.sh#L11-L52 |
| orchagent and portsyncd default an absent `switch_type` to "switch" | VERIFIED | https://github.com/sonic-net/sonic-swss/blob/177c7a009f5e91a74665c9059773a0d6eff210d0/orchagent/main.cpp#L183-L206 |
| `config apply-patch` has hidden `-i/--ignore-path` and `-n/--ignore-non-yang-tables` | VERIFIED + observed | https://github.com/sonic-net/sonic-utilities/blob/61e324d0fd6f8dfdfbe4729e51a5e4f5a4bf8eaa/config/main.py#L1848-L1849 |
| `apply-patch -i /DEVICE_METADATA/localhost/switch_type` with a remove op succeeds; strict GCU works afterwards | Observed | `artifacts/evidence/probe-2026-11-29/gcu3-sb.txt`, `gcu2-sa.txt` |
| Upstream issue tracking this | UNVERIFIED (none found) | — |

## 13. Community write-up cross-check

- "Run SONiC in containerlab: sonic-vs Step by Step", NetPilot blog (vendor), posted 2026-10-30, updated 2026-11-09: https://www.netpilot.io/blog/sonic-containerlab (shared by the user; read via Fable).
- **Agrees with our observations:** the port mapping, bgpd stopped by default, vtysh as the BGP path, no sudo, the `config interface` CLI, and `docker restart` losing the node.
- **Adds:** the blog uses `no bgp ebgp-requires-policy`. We deliberately do **not**, and use explicit route-maps instead (ADR-0007). It also configures the fabric through a bind-mounted script plus Containerlab `exec`.
- **Differs:** the blog reports `show version` failing with `KeyError: 'debian_version'`; we saw a sudo failure. Probably a build difference.

## 5. gNMI

| Fact | Confidence | Source |
|---|---|---|
| **docker-sonic-vs has no gnmi/telemetry program** (FEATURE list: swss, bgp, teamd, nat, database, lldp, snmp, dhcp_relay, macsec) | VERIFIED template | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/platform/vs/docker-sonic-vs/Dockerfile.j2 , …/supervisord.conf.j2 |
| `sonic-vs.img` (sonic-vm kind) builds with `INCLUDE_SYSTEM_GNMI = y`, `INCLUDE_MGMT_FRAMEWORK = y` | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/rules/config |
| CONFIG_DB `GNMI|gnmi` (port, client_auth, user_auth, …), `GNMI|certs` (ca_crt, server_crt, server_key), `GNMI_CLIENT_CERT` | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/src/sonic-yang-models/yang-models/sonic-gnmi.yang |
| Without certs, `gnmi-native.sh` starts `--noTLS` bound to 127.0.0.1 (master) | VERIFIED (summary) | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/master/dockers/docker-sonic-gnmi/gnmi-native.sh |
| **Conflict:** default port 8080 (script) vs 50051 (README examples) | — | https://github.com/sonic-net/sonic-gnmi |
| Targets: APPL_DB, ASIC_DB, COUNTERS_DB, CONFIG_DB, STATE_DB, OTHERS, OC-YANG via translib | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-gnmi/master/doc/grpc_telemetry.md |
| Per-path SAMPLE/ON_CHANGE support | UNVERIFIED | — |

## 6. FRR / ECMP

| Fact | Confidence | Source |
|---|---|---|
| FRR versions: master 10.7.1, **202511 10.4.1**, 202505 10.3 | VERIFIED | https://raw.githubusercontent.com/sonic-net/sonic-buildimage/202511/rules/frr.mk |
| Without `multipath-relax`, eBGP routes "from neighbours in the same AS are considered equal" | VERIFIED | https://docs.frrouting.org/en/latest/bgp.html |
| Both spines are AS 65000, so a leaf gets ECMP without multipath-relax if `maximum-paths` > 1 | INFERRED | same |
| Default `maximum-paths` in FRR or the SONiC templates | UNVERIFIED | — |
| By default, routes carrying the local AS are rejected (`allowas-in` needed to accept). Spine2 drops 65000-containing paths reflected via leaves, which is intended | INFERRED | same |
| `bgp ebgp-requires-policy` is on in the traditional profile, off in datacenter. Which one SONiC renders is UNVERIFIED | VERIFIED / UNVERIFIED | same |

## 7. sonic-vs data plane

| Fact | Confidence | Source |
|---|---|---|
| vslib forwards tap↔veth per port (`hostif_create_tap_veth_forwarding`); there is no ASIC | VERIFIED mechanism | https://raw.githubusercontent.com/sonic-net/sonic-sairedis/master/vslib/SwitchStateBaseHostif.cpp |
| Forwarding is done by the Linux kernel; ASIC_DB shows SAI programming only, not hardware hashing | INFERRED | — |

## 7a. Observed on the live full fabric (Slice C, 2026-11-29)

| Fact | Confidence | Evidence |
|---|---|---|
| ECMP routes in ASIC_DB point to `SAI_OBJECT_TYPE_NEXT_HOP_GROUP` (`SAI_NEXT_HOP_GROUP_TYPE_DYNAMIC_UNORDERED_ECMP`), with `SAI_OBJECT_TYPE_NEXT_HOP_GROUP_MEMBER` objects whose next hops carry `SAI_NEXT_HOP_ATTR_IP`. The 4 remote prefixes on a leaf share one group | Observed | `tests/fixtures/contract/sonic-vs-202511-1290417/asic_db_*`, `milestones/slice-c/` |
| Single-path routes point to `SAI_OBJECT_TYPE_NEXT_HOP` | Observed | same |
| An admin-shutdown of a sonic-vs port does **not** drop carrier on the peer's veth end. The far side detects failure only on BGP hold-timer expiry | Observed (4 runs) | `milestones/slice-c/20261129T0605*`, `0608*` |
| FRR 10.4.1 renders `timers bgp 3 9` under `router bgp`; neighbor JSON has `bgpTimerConfiguredHoldTimeMsecs` and the negotiated `bgpTimerHoldTimeMsecs` | Observed (throwaway node) | ADR-0015 |
| Negotiated hold = the smaller of the local configured hold and the hold in the peer's OPEN; it changes only when the session re-establishes | Standard (RFC 4271 §4.2/§6.2) + observed in part: sessions kept 180 s until reset (Slice D); a 9 → 12 s change kept 9 s at the canary while the spines still ran 9 s (job b7beda6a). That a spine-side reset after both ends run 12 s yields 12 s is INFERRED, not yet observed live | https://www.rfc-editor.org/rfc/rfc4271 ; ADR-0015 addendum (2026-11-30) |
| Alpine 3.22 busybox `ping` supports `-i 0.2` | Observed | scenario measurements |
| COUNTERS_DB in docker-sonic-vs holds only name maps (no `FLEX_COUNTER_TABLE|PORT`), so the exporter uses kernel netdev stats | Observed | Slice E |

## 8. Ansible

| Fact | Confidence | Source |
|---|---|---|
| `dellemc.enterprise_sonic` targets Enterprise SONiC by Dell; README: community builds "not tested nor validated" | VERIFIED | https://raw.githubusercontent.com/ansible-collections/dellemc.enterprise_sonic/master/README.md |
| No collection verified for community SONiC | VERIFIED (none found) | — |

## 9–12. Tooling versions

| Component | Latest (2026-11-29) | Source |
|---|---|---|
| uv | 0.13.10 (installed, tarball sha256 `bf65ac1a…526c`) | https://api.github.com/repos/astral-sh/uv/releases/latest , https://docs.astral.sh/uv/getting-started/installation/ |
| gNMIc | v0.50.0; Prometheus output `expiration` (0→60s, negative disables) | https://gnmic.openconfig.net/user_guide/outputs/prometheus_output/ |
| Docker Engine | 29.10.1 installed from the official apt repo (key fingerprint `9DC8 5822 9FC7 DD38 854A E2D8 8D81 803C 0EBF CD88`) | https://docs.docker.com/engine/install/ubuntu/ |
| Docker FORWARD DROP behaviour and the `ip-forward-no-drop` option | VERIFIED | https://docs.docker.com/engine/network/packet-filtering-firewalls/ |
| Prometheus | v3.16.0 | https://api.github.com/repos/prometheus/prometheus/releases |
| Alertmanager | v0.35.1 | https://api.github.com/repos/prometheus/alertmanager/releases/latest |
| Grafana OSS | v13.3.2 | https://api.github.com/repos/grafana/grafana/releases/latest |

## Open conflicts to resolve on the image (Slice B)
1. Routing-mode default (YANG `unified` vs init script `separated`).
2. Default credentials.
3. gNMI default port (relevant only for sonic-vm).
4. Whether GCU and `config save` work under supervisord in docker-sonic-vs.
5. FRR `maximum-paths` and `ebgp-requires-policy` as rendered on the image.
