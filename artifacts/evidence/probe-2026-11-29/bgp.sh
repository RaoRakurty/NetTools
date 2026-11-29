echo "=== supervisor bgpd/zebra/staticd now"; supervisorctl status bgpd zebra staticd
echo "=== supervisord conf for bgpd"; grep -rn -A8 '^\[program:bgpd\]' /etc/supervisor/ 2>/dev/null | head -14
echo "=== cfgd binaries"; ls /usr/local/bin /usr/bin 2>/dev/null | grep -iE 'cfgd|bgpmon|frrcfg' ; pip3 list 2>/dev/null | grep -iE 'bgpcfgd|frrcfgd|sonic-bgp'; python3 -c 'import bgpcfgd' 2>&1 | tail -1; ls /usr/local/lib/python3.11/dist-packages | grep -iE 'bgp|frr'
echo "=== frr daemons file"; grep -E '^(bgpd|zebra|staticd|bfdd)=' /etc/frr/daemons
echo "=== start.sh bgp lines"; grep -n -iE 'bgp|frr|supervisorctl start' /usr/bin/start.sh | head -30
echo "=== frr templates present?"; ls /usr/share/sonic/templates/ 2>/dev/null | grep -iE 'bgp|frr' | head; ls -d /usr/share/sonic/templates/bgpd 2>&1
echo "=== try start bgpd"; supervisorctl start bgpd; sleep 3; supervisorctl status bgpd; vtysh -c 'show bgp summary' 2>&1 | head -5
echo "=== bgpd log tail"; tail -5 /var/log/supervisor/bgpd*.log 2>/dev/null; ls /var/log/supervisor/ 2>/dev/null | head
