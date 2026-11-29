for i in $(seq 120); do supervisorctl status intfmgrd 2>/dev/null | grep -q RUNNING && [ "$(redis-cli -n 4 KEYS 'PORT|*' | wc -l)" -ge 2 ] && break; sleep 2; done; sleep 5
q(){ grep -vE 'SyntaxWarning|auth_protocol\) is 0|^libyang'; }
echo '[{"op":"remove","path":"/DEVICE_METADATA/localhost/switch_type"}]' > /tmp/norm.json
echo "=== normalize via GCU -i"; config apply-patch -i /DEVICE_METADATA/localhost/switch_type /tmp/norm.json 2>&1 | q | tail -2; echo "rc=${PIPESTATUS[0]} switch_type=[$(redis-cli -n 4 HGET 'DEVICE_METADATA|localhost' switch_type)]"
cat > /tmp/p.json <<J
[{"op":"add","path":"/LOOPBACK_INTERFACE","value":{"Loopback0":{},"Loopback0|10.255.0.11/32":{}}},
 {"op":"add","path":"/INTERFACE","value":{"Ethernet0":{},"Ethernet0|10.0.0.1/31":{}}},
 {"op":"add","path":"/PORT/Ethernet0/admin_status","value":"up"}]
J
echo "=== strict GCU dry-run"; config apply-patch -d /tmp/p.json 2>&1 | q | tail -2; echo "rc=${PIPESTATUS[0]}"
echo "=== checkpoint pre"; config checkpoint pre 2>&1 | q | tail -1
echo "=== strict GCU apply"; config apply-patch /tmp/p.json 2>&1 | q | tail -2; echo "rc=${PIPESTATUS[0]}"
sleep 2; ip -br addr show | grep -E '^(Ethernet0|Loopback0) '
echo "=== reapply same patch (idempotency)"; config apply-patch /tmp/p.json 2>&1 | q | tail -2; echo "rc=${PIPESTATUS[0]}"
echo "=== rollback to pre"; config rollback pre 2>&1 | q | tail -2; echo "rc=${PIPESTATUS[0]}"
sleep 2; echo "INTERFACE keys after rollback: $(redis-cli -n 4 KEYS 'INTERFACE|*' | wc -l)"; ip -br addr show | grep -E '^(Ethernet0|Loopback0) ' || echo "no addrs (rolled back)"
echo "=== frr-reload"; ls -la /usr/lib/frr/frr-reload.py 2>&1; python3 /usr/lib/frr/frr-reload.py --help 2>&1 | head -3
