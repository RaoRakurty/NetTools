for i in $(seq 120); do supervisorctl status bgpd 2>/dev/null | grep -q RUNNING && supervisorctl status intfmgrd | grep -q RUNNING && break; sleep 2; done
echo "=== supervisor (running)"; supervisorctl status | grep RUNNING | awk '{print $1}' | tr '\n' ' '; echo
echo "=== sonic_version.yml"; cat /etc/sonic/sonic_version.yml 2>&1 | head -20
echo "=== show version"; show version 2>&1 | head -15
echo "=== routing mode / frr_mgmt"; redis-cli -n 4 HGETALL "DEVICE_METADATA|localhost"
echo "=== CONFIG_DB keys"; redis-cli -n 4 KEYS '*' | sed 's/|.*//' | sort | uniq -c
echo "=== PORT names/aliases/lanes"; for k in $(redis-cli -n 4 KEYS 'PORT|*' | sort -t'|' -k2 -V | head -6); do echo "$k $(redis-cli -n 4 HGET $k alias) lanes=$(redis-cli -n 4 HGET $k lanes) admin=$(redis-cli -n 4 HGET $k admin_status)"; done; redis-cli -n 4 KEYS 'PORT|*' | wc -l
echo "=== kernel links"; ip -br link | head -14
echo "=== lanemap / vs port map"; ls /usr/share/sonic/hwsku/ 2>&1; head -5 /usr/share/sonic/hwsku/lanemap.ini 2>&1
echo "=== frr"; vtysh -c 'show version' 2>&1 | head -2; vtysh -c 'show running-config' 2>&1 | head -60
echo "=== bgp daemons"; ps -eo args | grep -E 'bgpcfgd|frrcfgd|bgpmon|staticroutebfd' | grep -v grep
echo "=== frr files"; ls -la /etc/frr/ 2>&1
echo "=== tools"; for c in config show sonic-cfggen sonic-db-cli redis-cli vtysh gnmi_server telemetry; do printf '%s ' $c; command -v $c || echo MISSING; done
echo "=== GCU"; config apply-patch --help 2>&1 | head -5; config checkpoint --help 2>&1 | head -3; config replace --help 2>&1 | head -3
echo "=== config save help"; config save --help 2>&1 | head -4
echo "=== systemd?"; ps -p 1 -o comm=
echo "=== users"; getent passwd admin; ls /etc/sonic/
