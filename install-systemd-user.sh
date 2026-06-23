#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SERVICE_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_FILE="$SERVICE_DIR/fritz-dvr.service"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "systemctl nicht gefunden." >&2
  exit 1
fi

mkdir -p "$SERVICE_DIR"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Fritz!DVR Alpha
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
ExecStart=$SCRIPT_DIR/run.sh foreground
ExecStop=$SCRIPT_DIR/run.sh stop
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now fritz-dvr.service

echo "Installiert und gestartet: $SERVICE_FILE"
echo "Status: systemctl --user status fritz-dvr.service"
