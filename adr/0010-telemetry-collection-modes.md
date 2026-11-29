# ADR-0010: Telemetry collection modes

- **Status:** Accepted. Polling is live-verified on sonic-vs (Slice E). gNMI streaming is live-verified on a standalone sonic-vm of the same build (Slice F); it is impossible on sonic-vs
- **Date:** 2026-11-29

## Context
The spec requires a polling exporter, and real gNMI streaming where the image supports it. docker-sonic-vs ships **no gNMI server** (verified: no `gnmi_server` or `telemetry` binary). COUNTERS_DB holds only name maps, because there's no `FLEX_COUNTER_TABLE|PORT` in the default config, and enabling it would be a config change.

## Options
1. **Host-side polling exporter over `docker exec`** (read-only): vtysh JSON, supervisorctl, redis-cli reads, and `ip -j -s link` counters.
2. gNMI via gNMIc into Prometheus. Not possible on docker-sonic-vs; needs sonic-vm.
3. SNMP. In the FEATURE list but not verified running, and less structured.

## Decision
Option 1 for the MVP.
- One exporter process on the host, run as the operator. It needs Docker access, and no container gets the socket (threat model T8).
- It binds to the `netops360-telemetry` bridge gateway (172.31.250.1:9180), so Prometheus in compose scrapes it without host networking and without exposure on pnet0.
- Interface byte and error counters come from the kernel netdev stats (`ip -j -s link`), labelled as such.
- Each scrape is built from the latest snapshot, so vanished series disappear. A failed device exposes only `device_up=0` and the error counter. Counter resets are handled by Prometheus `rate()`.

gNMI (Slice F) stays **BLOCKED for sonic-vs**. The path forward is one `sonic-vm` node from the same build 1290417 (`sonic-vs.img.gz`, where `INCLUDE_SYSTEM_GNMI=y`), using KVM on this host.

## Consequences
- Telemetry freshness is bounded by the poll interval (15 s) plus a poll cycle of 1.5–3.8 s measured.
- Kernel counters reflect the vslib tap/veth path, not ASIC counters (a limitation that's documented).

## Verification evidence
Slice E live runs:
- Prometheus target UP; `sum by(device)(netops_bgp_neighbor_up)` = 2 per leaf, 3 per spine.
- Grafana `/api/ds/query` returned 12.
- Stale-telemetry drill: ExporterDown fired at +36 s and TelemetryStale at +81 s, resolving 9 s after restart.
- BGP-down and interface-down alerts fired during the Slice C uplink-failure scenario.

## gNMI outcome (Slice F, 2026-11-29)
- On `vrnetlab/sonic_sonic-vs:202511-1290417`, gNMI is enabled by default. It **listens in plaintext with no authentication on `*:8080`**: a Capabilities call and an APPL_DB Get succeeded from the host before TLS was configured.
- We configure mutual TLS from a lab CA (`netops pki`), plus `GNMI|gnmi client_auth=true user_auth=cert` and `GNMI_CLIENT_CERT|netops360-collector` with role `gnmi_readonly`. After that, plaintext, no-client-cert, skip-verify and unregistered-CN clients are all refused.
- **Verified:**
  - ON_CHANGE on APPL_DB/STATE_DB `PORT_TABLE/Ethernet0`.
  - SAMPLE on COUNTERS_DB `COUNTERS/Ethernet*` (2 s).
  - sync_response at 0.06 s.
  - A real update 0.43 s after `config interface shutdown`.
  - Reconnect and resync 5.5 s after the gNMI service restarts.
- **Not verified:** wildcard `PORT_TABLE/Ethernet*` on APPL_DB returned empty. sonic-gnmi ignored `heartbeat_interval`, so Prometheus export of slowly changing state uses SAMPLE, with gnmic `expiration` set.
- Evidence: `artifacts/evidence/probe-gnmi-2026-11-29/` (gate bundle `bundles/20261129T080013Z-2853a961fb31`).

## Addendum (2026-11-29): gNMI collector live in the fabric
gnmic runs on the host at 172.31.250.1:9273 (Prometheus job `netops-gnmi`). Recording rules produce `netops:gnmi_interface_*`, and there are alerts `NetOpsGnmiCollectorDown` and `NetOpsGnmiStreamSilent`.

Two server defects were observed and worked around:
1. sonic-gnmi serves **one stream per connection**, so the generated gnmic config opens one connection per subscription.
2. SAMPLE on several COUNTERS paths refreshes only the last port, so port counters use `on_change` in `intent/telemetry.yml`.

Evidence: `artifacts/evidence/milestones/slice-f-fabric/`.

## Revisit triggers
A sonic-vm node is added (Slice F); FLEX_COUNTER enabled through intent; hardware.
