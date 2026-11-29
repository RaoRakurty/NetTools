#!/usr/bin/env bash
# Start/stop the gNMI collector (gnmic) on the host, like the polling exporter:
# it holds the collector's client key (secrets/pki, 0600), so it never runs in a
# container, and it serves its Prometheus output only on the telemetry bridge
# gateway (listen address comes from the generated config, never 0.0.0.0).
#   telemetry/gnmic-ctl.sh start|stop|restart|status
# Env: ENV (default full-gnmi; uses artifacts/generated/$ENV/telemetry/gnmic.yml),
#      GNMIC (default ~/.local/bin/gnmic, v0.50.0).
set -euo pipefail
cd "$(dirname "$0")/.."
ENV="${ENV:-full-gnmi}"
GNMIC="${GNMIC:-$(command -v gnmic || echo "$HOME/.local/bin/gnmic")}"
CONFIG="artifacts/generated/$ENV/telemetry/gnmic.yml"
DIR=tmp/telemetry
PIDFILE="$DIR/gnmic.pid"
LOG="$DIR/gnmic.log"
mkdir -p "$DIR"

running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }
listen() { sed -n 's/^ *listen: *//p' "$CONFIG" | head -1; }

case "${1:-status}" in
  start)
    if running; then echo "gnmic already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    [[ -f "$CONFIG" ]] || { echo "no $CONFIG (environment without gNMI targets?)" >&2; exit 4; }
    addr="$(listen)"
    case "$addr" in
      172.31.*:*|127.*:*) ;;
      *) echo "refusing to start: gnmic listen '$addr' is not on 127/8 or the project pool 172.31/16" >&2; exit 4 ;;
    esac
    for f in secrets/pki/ca/ca.crt secrets/pki/clients/netops360-collector/client.crt \
             secrets/pki/clients/netops360-collector/client.key; do
      [[ -f "$f" ]] || { echo "missing $f; run 'make pki-init'" >&2; exit 4; }
    done
    nohup "$GNMIC" --config "$CONFIG" subscribe >>"$LOG" 2>&1 </dev/null &
    echo $! >"$PIDFILE"
    sleep 3
    if running; then echo "gnmic started (pid $(cat "$PIDFILE"), $CONFIG, metrics http://$addr/metrics, log $LOG)"
    else echo "gnmic failed to start; see $LOG" >&2; tail -5 "$LOG" >&2; exit 1; fi
    ;;
  stop)
    if running; then
      pid="$(cat "$PIDFILE")"
      kill -TERM "$pid"
      for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then echo "gnmic did not stop (pid $pid)" >&2; exit 1; fi
      echo "gnmic stopped (pid $pid)"
    else
      echo "gnmic not running"
    fi
    rm -f "$PIDFILE"
    ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if running; then
      addr="$(listen)"
      n=$(curl -fsS --max-time 5 "http://$addr/metrics" 2>/dev/null | grep -c '^netops_gnmi_' || true)
      echo "gnmic running (pid $(cat "$PIDFILE")); $n netops_gnmi_* samples at http://$addr/metrics"
    else
      echo "gnmic not running"; exit 1
    fi
    ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
