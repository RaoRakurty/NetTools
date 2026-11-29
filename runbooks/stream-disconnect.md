# Runbook: gNMI stream disconnect

A gNMI STREAM subscription dropped, stopped delivering updates, or did not resynchronise after a server restart.

Scope facts:

- Streaming exists only against a `sonic-vm` target (see [gnmi-unavailable](gnmi-unavailable.md)).
- The platform's only stream consumer today is `netops telemetry probe` (`telemetry/gnmi_probe.py`), which starts `gnmic subscribe` with `--retry 5s`. `artifacts/generated/full-gnmi/telemetry/gnmic.yml` describes a long-running collector (Prometheus output on 172.31.250.1:9273, `expiration` 60 s), but **no make target, control script, scrape job or alert runs or watches it**. Operating that collector is `UNVERIFIED`.
- Losing a stream never affects change safety: prechecks and the exporter use docker exec polling.

Measured behaviour (sonic-vm 202511/1290417, gate bundle `artifacts/evidence/probe-gnmi-2026-11-29/bundles/20261129T080013Z-2853a961fb31`): `sync_response` 0.06 s after subscribe; a real update 0.43 s after `config interface shutdown`; reconnect and resync 5.5 s after the gNMI server process restarts; one SAMPLE gap of 5.0 s at a 2 s interval during a port flap (`bundles/20261129T075057Z-...`).

## Symptoms

- `netops telemetry probe` reports `reconnect` or `initial-sync` or `stream` as `FAILED`.
- gnmic log lines such as `rpc error: code = Unavailable`, `retrying in 5s`, or no notifications after the first sync.
- For a gnmic Prometheus output: `netops_gnmi_*` series disappear 60 s after the last sample (that is `expiration` working, and the honest signal of a dead stream).
- No NetOps360 alert fires. Polling metrics stay healthy.

## Safe diagnostics

```bash
netops telemetry capabilities --env full-gnmi --device leaf3      # is the server answering at all?
netops pki status                                                # cert expiry is a classic "worked yesterday" cause
netops telemetry probe --env full-gnmi --device leaf3            # WITHOUT --allow-disruptive: capabilities, path discovery, stream, initial sync only
```

The non-disruptive probe changes nothing on the device but does write an evidence bundle; it records `real update and reconnect not run (needs --allow-disruptive)` as a limitation.

On the node (commands from the probe evidence; SSH form as in [gnmi-unavailable](gnmi-unavailable.md)):

```bash
$S 'sudo docker exec gnmi supervisorctl status'       # gnmi-native uptime: did the server restart?
$S 'sudo systemctl status gnmi --no-pager -n 5'       # restart count, start-limit
$S 'sudo docker logs --tail 15 gnmi'
$S 'sudo ss -ltn'                                     # :8080 listening
```

Cross-check the data source the stream reads, to separate "stream dead" from "nothing changed": `$S 'sonic-db-cli APPL_DB hgetall "PORT_TABLE:Ethernet0"'` (`UNVERIFIED` exact form; the probe reads this table through gNMI, not through this command).

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Capabilities fail | Server-side or TLS problem, not a stream problem | [gnmi-unavailable](gnmi-unavailable.md) |
| Stream reconnects and a new `sync_response` arrives within about 10 s of a server restart | Normal: gnmic `--retry 5s` resubscribed (baseline 5.5 s) | No action; note the restart cause |
| Stream up, synced, ON_CHANGE silent on an unchanged port | Expected: sonic-gnmi ignores `heartbeat_interval`, so nothing is sent until a change | Use SAMPLE for slow-changing state (as `intent/telemetry.yml` does) |
| ON_CHANGE series vanish from a Prometheus output after 60 s | Same cause combined with `expiration` | Same: SAMPLE subscriptions |
| SAMPLE gaps of a few seconds during a port flap | Observed once (5.0 s at 2 s interval) | Tolerate; do not alert below about 3 intervals |
| Wildcard `PORT_TABLE/Ethernet*` on APPL_DB returns nothing | Unsupported on this build | Per-port paths |
| Repeated disconnects every few minutes | Server crash loop, or gNMI restarted more than 3 times in 1200 s and systemd stopped it | Node diagnostics above; then [gnmi-unavailable](gnmi-unavailable.md) Recovery A |
| `tls: bad certificate` appears after working | Certificate expired or was rotated on one side only | [credential-cert-rotation](credential-cert-rotation.md) |

## Recovery

1. A healthy client recovers by itself: gnmic retries every 5 s and receives a fresh initial sync. Confirm with the non-disruptive probe.
2. If the server is down or rate-limited by systemd, use [gnmi-unavailable](gnmi-unavailable.md) Recovery A (`netops telemetry gnmi-tls ... --i-understand-this-writes`), which resets the start counter and restarts the service once.
3. To re-prove the full gate including real update and reconnect, run the disruptive probe **only with approval**: it flaps `--port-name` (default `Ethernet0`) and restarts the gNMI server process.

   ```bash
   make gnmi-probe GNMI_ENV=full-gnmi GNMI_DEVICE=leaf3     # = netops telemetry probe ... --allow-disruptive
   ```

4. Any consumer of streamed data must treat a missing sync or an expired series as "unknown", never as "last value still true". The polling path stays the source for automation decisions.

## Stop / escalation conditions

- The stream fails while Capabilities and Get succeed, repeatedly, with a healthy server (client or sonic-gnmi defect: capture and escalate).
- Recovery would require more than one gNMI restart in 20 minutes.
- Someone proposes to feed automation decisions from the stream before a supervised collector, scrape job and staleness alert exist.

## Evidence

- The probe bundle (gate steps with VERIFIED/FAILED, stream transcripts, timings); platform tag `sonic-vm`.
- gnmic stderr/log excerpt around the disconnect; node-side `systemctl status gnmi` output.
- `netops evidence verify <bundle>`. Compare timings with the baseline bundle named above.
