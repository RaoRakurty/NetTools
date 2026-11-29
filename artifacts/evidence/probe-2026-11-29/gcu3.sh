q(){ grep -vE 'SyntaxWarning|auth_protocol\) is 0|^libyang|^Patch (Sorter|Applier: localhost: (validating|sorting|simulating|getting))|since they do not'; }
echo '[{"op":"remove","path":"/DEVICE_METADATA/localhost/switch_type"}]' > /tmp/norm.json
echo "=== normalize"; config apply-patch -v -i /DEVICE_METADATA/localhost/switch_type /tmp/norm.json 2>&1 | q | tail -14; echo "rc=${PIPESTATUS[0]}"
echo '[{"op":"add","path":"/LOOPBACK_INTERFACE","value":{"Loopback0":{},"Loopback0|10.255.0.1/32":{}}}]' > /tmp/lo.json
echo "=== loopback"; config apply-patch -v /tmp/lo.json 2>&1 | q | tail -14; echo "rc=${PIPESTATUS[0]}"
redis-cli -n 4 KEYS 'LOOPBACK*'; redis-cli -n 4 HGETALL 'LOOPBACK_INTERFACE|Loopback0'
