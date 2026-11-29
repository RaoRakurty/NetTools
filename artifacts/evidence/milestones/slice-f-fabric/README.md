# Slice F milestone evidence: leaf3 as sonic-vm inside the full fabric (2026-11-29)

Environment `full-gnmi`: sonic-vs spines, leaf1 and leaf2, plus leaf3 as sonic-vm (vrnetlab, same build 1290417), reached over key-only SSH.

| Bundle | What it proves |
|---|---|
| `20261129T104557Z-93d2817bfee2` | Clean bootstrap from factory (`make lab-up-gnmi`, 4m10s). Split-unified routing mode, factory BGP neighbors removed, bgpcfgd stopped, FRR from intent |
| `20261129T105527Z-2bf0ef6b8620` | gNMI mTLS from the lab CA; CONFIG_DB saved afterwards |
| `20261129T105608Z-012a5faa710b` | gNMI probe: Capabilities, ON_CHANGE and SAMPLE, sync 0.06 s, real update 0.49 s, reconnect 5.43 s |
| `20261129T111230Z-3facc54b…` | No-op change through plan → approve → worker; leaf3 over SSH; 0 writes, SUCCEEDED (manifest platform tag predates the per-device tagging fix) |
| `20261129T111537Z-89dacbb11202` | Uplink failure leaf3/spine2 (authorized): leaf3 BGP down 2.69 s, spine2 detection 9.88 s, converged 11.52 s, worst loss 8.06 s, restore 10.20 s |
| `20261129T112811Z-0d5885f59f43` | Independent re-validation by the orchestrator: 50/50, drift 0 |
| `captures/` | Raw probe captures (redacted) with `SHA256SUMS`: bgpcfgd behaviour, hold times, persistence across `restart bgp`, exporter exec count, gNMI TLS negatives |

At the time of capture, Prometheus targets were all up (including `netops-gnmi`), `netops_device_up` was 1 for all 5 switches, and only Watchdog was firing.
