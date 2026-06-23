#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
CONFIG=${FRITZ_DVR_CONFIG:-"$SCRIPT_DIR/config.json"}
PYTHON=${PYTHON:-python3}
LOCK_DIR=${FRITZ_DVR_LOCK_DIR:-/tmp}
WORKER_LOCK="$LOCK_DIR/fritz-dvr-worker-$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}').lock"
WEB_LOCK="$LOCK_DIR/fritz-dvr-web-$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}').lock"

cd "$PROJECT_DIR"
mkdir -p "$SCRIPT_DIR/logs" "$SCRIPT_DIR/data" "$SCRIPT_DIR/recordings"

worker_pattern="fritz_epg.app --config $CONFIG --role worker"
web_pattern="fritz_epg.app --config $CONFIG --role web"
rtsp_pattern="fritz_epg.rtsp_dump"

start() {
  if [ ! -f "$CONFIG" ]; then
    echo "Keine Konfiguration gefunden: $CONFIG" >&2
    echo "Bitte zuerst ./fritz_epg/install.sh ausführen oder config.example.json nach config.json kopieren." >&2
    exit 1
  fi

  if ! pgrep -f "$worker_pattern" >/dev/null 2>&1; then
    flock -n "$WORKER_LOCK" \
      "$PYTHON" -m fritz_epg.app --config "$CONFIG" --role worker \
      >> "$SCRIPT_DIR/logs/worker.log" 2>&1 &
  fi

  if ! pgrep -f "$web_pattern" >/dev/null 2>&1; then
    flock -n "$WEB_LOCK" \
      "$PYTHON" -m fritz_epg.app --config "$CONFIG" --role web \
      >> "$SCRIPT_DIR/logs/web.log" 2>&1 &
  fi
}

stop() {
  web_pids="$(pgrep -f "$web_pattern" || true)"
  worker_pids="$(pgrep -f "$worker_pattern" || true)"
  flock_pids="$(pgrep -f "flock -n $WEB_LOCK|flock -n $WORKER_LOCK" || true)"

  if [ -n "$web_pids" ]; then
    kill -TERM $web_pids 2>/dev/null || true
  fi
  for _ in $(seq 1 20); do
    [ -z "$(pgrep -f "$web_pattern" || true)" ] && break
    sleep 0.25
  done

  if [ -n "$worker_pids" ]; then
    kill -TERM $worker_pids 2>/dev/null || true
  fi
  for _ in $(seq 1 40); do
    [ -z "$(pgrep -f "$worker_pattern" || true)" ] && break
    sleep 0.25
  done

  remaining="$(pgrep -f "$web_pattern|$worker_pattern" || true)"
  if [ -n "$remaining" ]; then
    kill -KILL $remaining 2>/dev/null || true
  fi

  if [ -n "$flock_pids" ]; then
    kill -TERM $flock_pids 2>/dev/null || true
  fi
}

status() {
  pgrep -af "$web_pattern|$worker_pattern|$rtsp_pattern|flock -n $WEB_LOCK|flock -n $WORKER_LOCK" || true
  "$SCRIPT_DIR/status.py" --config "$CONFIG" || true
}

case "${1:-start}" in
  start)
    start
    ;;
  foreground)
    start
    wait
    ;;
  stop)
    stop
    ;;
  restart)
    stop
    start
    ;;
  status)
    status
    ;;
  *)
    echo "Usage: $0 [start|foreground|stop|restart|status]" >&2
    exit 2
    ;;
esac
