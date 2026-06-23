#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
CONFIG=${FRITZ_DVR_CONFIG:-"$SCRIPT_DIR/config.json"}
PYTHON=${PYTHON:-python3}
LOCK_DIR=${FRITZ_DVR_LOCK_DIR:-/tmp}
LOCK="$LOCK_DIR/fritz-dvr-worker-$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}').lock"

cd "$PROJECT_DIR"
mkdir -p "$SCRIPT_DIR/logs" "$SCRIPT_DIR/data" "$SCRIPT_DIR/recordings"
exec flock -n "$LOCK" \
  "$PYTHON" -m fritz_epg.app --config "$CONFIG" --role worker \
  >> "$SCRIPT_DIR/logs/worker.log" 2>&1
