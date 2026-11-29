#!/usr/bin/env bash
# Start/stop the NetOps360 polling exporter on the host (it needs docker exec
# access, so it never runs in a container -- threat T8).
#   telemetry/exporter-ctl.sh start|stop|restart|status
# Env: ENV (default full), LISTEN (default 172.31.250.1:9180 = telemetry bridge gateway).
set -euo pipefail
cd "$(dirname "$0")/.."
ENV="${ENV:-full}"
LISTEN="${LISTEN:-172.31.250.1:9180}"
UV="${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}"
DIR=tmp/telemetry
PIDFILE="$DIR/exporter.pid"
LOG="$DIR/exporter.log"
mkdir -p "$DIR"

running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "${1:-status}" in
  start)
    if running; then echo "exporter already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    "$UV" sync --locked --quiet   # then exec the venv entry point so $! is the exporter itself
    nohup .venv/bin/netops telemetry exporter --env "$ENV" --listen "$LISTEN" \
      >>"$LOG" 2>&1 </dev/null &
    echo $! >"$PIDFILE"
    sleep 2
    if running; then echo "exporter started (pid $(cat "$PIDFILE"), $LISTEN, log $LOG)"
    else echo "exporter failed to start; see $LOG" >&2; tail -5 "$LOG" >&2; exit 1; fi
    ;;
  stop)
    if running; then
      pid="$(cat "$PIDFILE")"
      kill -TERM "$pid"
      for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then echo "exporter did not stop (pid $pid)" >&2; exit 1; fi
      echo "exporter stopped (pid $pid)"
    else
      echo "exporter not running"
    fi
    rm -f "$PIDFILE"
    ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if running; then echo "exporter running (pid $(cat "$PIDFILE"))"; else echo "exporter not running"; exit 1; fi
    ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
