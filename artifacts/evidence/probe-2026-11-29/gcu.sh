# args via env: NODE_IP0 NODE_IP1 LO
cat > /tmp/p.json <<J
[
 {"op":"remove","path":"/DEVICE_METADATA/localhost/switch_type"},
 {"op":"add","path":"/LOOPBACK_INTERFACE","value":{"Loopback0":{},"Loopback0|${LO}/32":{}}},
 {"op":"add","path":"/INTERFACE","value":{"${P0}":{},"${P0}|${IP0}/31":{},"${P1}":{},"${P1}|${IP1}/31":{}}},
 {"op":"add","path":"/PORT/${P0}/admin_status","value":"up"},
 {"op":"add","path":"/PORT/${P1}/admin_status","value":"up"}
]
J
echo "=== dry-run"; config apply-patch --dry-run /tmp/p.json 2>&1 | grep -v SyntaxWarning | grep -v 'auth_protocol) is 0' | tail -4
echo "=== apply"; time config apply-patch /tmp/p.json 2>&1 | grep -v SyntaxWarning | grep -v 'auth_protocol) is 0' | tail -6
echo "=== CONFIG_DB"; redis-cli -n 4 KEYS 'INTERFACE*'; redis-cli -n 4 KEYS 'LOOPBACK*'
echo "=== APPL_DB INTF"; redis-cli -n 0 KEYS 'INTF_TABLE*'
echo "=== kernel"; ip -br addr show | grep -E "Ethernet|Loopback"
echo "=== checkpoint"; config checkpoint netops-probe 2>&1 | tail -2; config list-checkpoints 2>&1 | tail -2
echo "=== save"; config save -y 2>&1 | tail -2; python3 -c "import json;d=json.load(open('/etc/sonic/config_db.json'));print('saved INTERFACE' , sorted(d.get('INTERFACE',{})))"
