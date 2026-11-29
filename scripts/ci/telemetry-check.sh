#!/usr/bin/env bash
# Static checks of the monitoring config with the SAME pinned images compose.yml
# runs (digests are read from compose.yml, the single source of truth):
#   promtool check config / check rules / test rules, amtool check-config.
# Containers: no network, read-only rootfs, non-root, all capabilities dropped,
# config mounted read-only. Needs docker (GitHub-hosted runners have it).
#
# Usage: scripts/ci/telemetry-check.sh
set -euo pipefail
compose=compose.yml
prom=$(grep -oE 'prom/prometheus@sha256:[0-9a-f]{64}' "$compose" | sort -u)
am=$(grep -oE 'prom/alertmanager@sha256:[0-9a-f]{64}' "$compose" | sort -u)
[[ $(wc -l <<<"$prom") -eq 1 && -n "$prom" ]] || { echo "expected one prometheus digest in $compose" >&2; exit 1; }
[[ $(wc -l <<<"$am") -eq 1 && -n "$am" ]] || { echo "expected one alertmanager digest in $compose" >&2; exit 1; }
echo "prometheus image: $prom"
echo "alertmanager image: $am"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Alertmanager reads its webhook bearer token from a file at runtime. The real
# token is git-ignored and never exists in CI; mount a dummy at the same path.
mkdir -p "$work/secrets"
printf 'ci-placeholder-not-a-secret\n' >"$work/secrets/alertmanager_webhook_token"
chmod 0644 "$work/secrets/alertmanager_webhook_token"

run() {
    docker run --rm --network none --read-only --tmpfs /tmp:rw,size=64m --cap-drop ALL \
        --security-opt no-new-privileges --user 65534:65534 "$@"
}
prom_mounts=(-v "$PWD/telemetry/prometheus:/etc/prometheus:ro")
run "${prom_mounts[@]}" --entrypoint /bin/promtool "$prom" \
    check config /etc/prometheus/prometheus.yml
run "${prom_mounts[@]}" --entrypoint /bin/promtool "$prom" \
    check rules /etc/prometheus/rules/netops.yml
run "${prom_mounts[@]}" --entrypoint /bin/promtool "$prom" \
    test rules /etc/prometheus/tests/netops_test.yml
run -v "$PWD/telemetry/alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" \
    -v "$work/secrets:/etc/alertmanager/secrets:ro" \
    --entrypoint /bin/amtool "$am" check-config /etc/alertmanager/alertmanager.yml
# Routing contract: the Watchdog dead man's switch and the incident-age reminder
# must never reach the incident webhook; network alerts must.
route_test() {
    local want=$1; shift
    local got
    got=$(run -v "$PWD/telemetry/alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" \
        --entrypoint /bin/amtool "$am" config routes test \
        --config.file=/etc/alertmanager/alertmanager.yml "$@")
    [[ "$got" == "$want" ]] || { echo "route for $*: got '$got', want '$want'" >&2; exit 1; }
    echo "route $* -> $got"
}
route_test null alertname=Watchdog severity=none
route_test operator-attention alertname=NetOpsIncidentOpenTooLong severity=warning
route_test netops360-api alertname=NetOpsWorkerDown severity=warning
route_test netops360-api alertname=NetOpsBgpNeighborDown device=leaf1 severity=critical
echo "telemetry config checks: OK"
