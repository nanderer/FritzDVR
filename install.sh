#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
CONFIG="$SCRIPT_DIR/config.json"
EXAMPLE="$SCRIPT_DIR/config.example.json"
PYTHON=${PYTHON:-python3}

ask() {
  prompt=$1
  default=$2
  printf "%s [%s]: " "$prompt" "$default" >&2
  IFS= read -r value || value=
  if [ -z "$value" ]; then
    printf "%s" "$default"
  else
    printf "%s" "$value"
  fi
}

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Fehlendes Programm: $1" >&2
    exit 1
  fi
}

need_cmd "$PYTHON"
need_cmd flock
need_cmd ffmpeg
need_cmd ffprobe
need_cmd pgrep

cd "$PROJECT_DIR"

if [ ! -f "$EXAMPLE" ]; then
  echo "Fehlt: $EXAMPLE" >&2
  exit 1
fi

default_recordings="$SCRIPT_DIR/recordings"
default_box="http://fritz.box"
default_bind="0.0.0.0"
default_port="8090"

echo "Fritz!DVR Alpha Setup"
echo
echo "Hinweis: Die Weboberfläche hat keine Anmeldung. Bitte nur im vertrauenswürdigen Heimnetz betreiben."
echo

if [ -f "$CONFIG" ]; then
  printf "Vorhandene config.json überschreiben? [y/N]: " >&2
  IFS= read -r overwrite || overwrite=
  case "$overwrite" in
    y|Y|yes|YES|j|J|ja|JA) ;;
    *) echo "Abgebrochen."; exit 0 ;;
  esac
fi

fritzbox_url=$(ask "URL/IP der FRITZ!Box Cable oder SAT>IP-Box" "$default_box")
recordings_dir=$(ask "Aufnahmeverzeichnis" "$default_recordings")
bind_addr=$(ask "Webserver Bind-Adresse" "$default_bind")
port=$(ask "Webserver Port" "$default_port")
max_parallel=$(ask "Maximale parallele SAT>IP-Streams" "1")
source_ips=$(ask "Optionale lokale Quell-IPs, kommagetrennt leer lassen für Standard-IP" "")

mkdir -p "$recordings_dir" "$SCRIPT_DIR/data" "$SCRIPT_DIR/logs"

"$PYTHON" - "$CONFIG" "$fritzbox_url" "$recordings_dir" "$bind_addr" "$port" "$max_parallel" "$source_ips" <<'PY'
import json
import sys
from pathlib import Path

config_path = Path(sys.argv[1])
source_ips = [item.strip() for item in sys.argv[7].split(",") if item.strip()]
config = {
    "fritzbox_url": sys.argv[2].rstrip("/"),
    "bind": sys.argv[4],
    "port": int(sys.argv[5]),
    "import_interval_hours": 6,
    "epg_capture_seconds": 200,
    "padding_before_minutes": 6,
    "padding_after_minutes": 16,
    "max_parallel_recordings": int(sys.argv[6]),
    "recording_source_ips": source_ips,
    "recordings_dir": sys.argv[3],
    "database": "./data/epg.sqlite3",
}
config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

echo
echo "Konfiguration geschrieben: $CONFIG"
echo "Teste FRITZ!Box-Zugriff und scanne Sender/EPG ..."

if "$PYTHON" -m fritz_epg.app --config "$CONFIG" --import-once; then
  echo
  echo "Scan erfolgreich."
else
  echo
  echo "Scan fehlgeschlagen. Prüfe FRITZ!Box-URL, DVB-C/SAT>IP-Funktion und Netzwerk." >&2
  echo "Die config.json bleibt erhalten und kann angepasst werden." >&2
  exit 1
fi

echo
echo "Starte Fritz!DVR ..."
"$SCRIPT_DIR/run.sh" start

echo
echo "Fertig."
echo "Weboberfläche: http://localhost:$port/"
echo "Status:        $SCRIPT_DIR/run.sh status"
echo "Stoppen:       $SCRIPT_DIR/run.sh stop"
echo
echo "Optional systemd user service installieren:"
echo "  $SCRIPT_DIR/install-systemd-user.sh"
