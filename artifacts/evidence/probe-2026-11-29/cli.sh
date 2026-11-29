f(){ echo "+ $*"; "$@" 2>&1 | grep -vE 'SyntaxWarning|auth_protocol\) is 0' | tail -3; echo "rc=${PIPESTATUS[0]}"; }
f config loopback add Loopback0
f config interface ip add Loopback0 ${LO}/32
f config interface ip add ${P0} ${IP0}/31
f config interface ip add ${P1} ${IP1}/31
f config interface startup ${P0}
f config interface startup ${P1}
sleep 3
echo "=== CONFIG_DB"; redis-cli -n 4 KEYS 'INTERFACE*'; redis-cli -n 4 KEYS 'LOOPBACK_INTERFACE*'; redis-cli -n 4 HGET "PORT|${P0}" admin_status
echo "=== APPL_DB"; redis-cli -n 0 KEYS 'INTF_TABLE*'; redis-cli -n 0 HGETALL "PORT_TABLE:${P0}" | paste - - | grep -E 'admin|oper'
echo "=== STATE_DB"; redis-cli -n 6 KEYS 'INTERFACE_TABLE*'
echo "=== kernel"; ip -br addr show | grep -E "^(${P0}|${P1}|Loopback0) "
echo "=== idempotent re-add"; f config interface ip add ${P0} ${IP0}/31
