Captured on the Slice F probe node (containerlab kind sonic-vm, image
vrnetlab/sonic_sonic-vs:202511-1290417 = SONiC.202511.1290417-199608ef8, gnmic v0.50.0),
2026-11-29. Sources: artifacts/evidence/probe-gnmi-2026-11-29/
  gnmic-capabilities.json        gnmic capabilities --format json (plaintext, before TLS)
  gnmic-subscribe-appl-port.json gnmic subscribe --format json, APPL_DB PORT_TABLE/Ethernet0 on-change
  ps-telemetry-notls.txt         telemetry command line with no GNMI|* config
  ps-telemetry-tls.txt           telemetry command line after GNMI|certs + GNMI|gnmi (cert auth)
  frr_running_config.factory.txt FRR running config of a factory sonic-vm (leaf3, full-gnmi lab, 2026-11-29T10:45Z,
                                 before any netops360 write): bgpcfgd-rendered router bgp 65100, 31 T2 neighbors
                                 (bootstrap pre-snapshot, artifacts/evidence/20261129T104557Z-93d2817bfee2)
