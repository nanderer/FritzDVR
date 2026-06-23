#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
LOCAL_TZ = ZoneInfo("Europe/Berlin")


def load_config(path: Path = ROOT / "config.json") -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    for key in ("recordings_dir", "database"):
        value = Path(config[key]).expanduser()
        config[key] = str(value if value.is_absolute() else (path.parent / value).resolve())
    return config


def fmt_ts(value: int) -> str:
    return dt.datetime.fromtimestamp(value, LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def fmt_bytes(value: int) -> str:
    number = float(value)
    unit = "B"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if number < 1024 or unit == "TiB":
            break
        number /= 1024
    return f"{number:.1f} {unit}" if unit != "B" else f"{int(number)} B"


def parse_rtsp_processes() -> list[dict]:
    try:
        output = subprocess.check_output(
            ["pgrep", "-af", r"python3? .* -m fritz_epg.rtsp_dump|python3? -m fritz_epg.rtsp_dump"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return []
    processes = []
    for line in output.splitlines():
        pid_text, _, cmd = line.partition(" ")
        def arg_value(name: str) -> str:
            match = re.search(rf"{re.escape(name)}(?:=| )([^ ]+)", cmd)
            return match.group(1) if match else ""
        output_path = Path(arg_value("--output")) if arg_value("--output") else None
        url = arg_value("--url")
        local_ip = arg_value("--local-ip")
        frequency = None
        freq_match = re.search(r"[?&]freq=(\d+)", url)
        if freq_match:
            frequency = int(freq_match.group(1))
        size = output_path.stat().st_size if output_path and output_path.exists() else 0
        etimes = 0
        try:
            etimes = int(subprocess.check_output(["ps", "-o", "etimes=", "-p", pid_text], text=True).strip())
        except Exception:
            pass
        bitrate_bps = (size * 8 / max(1, etimes)) if size else 0.0
        log_text = ""
        if output_path:
            try:
                log_text = output_path.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        session = client_port = server_port = transport = ""
        match = re.search(r"session=([^ ]+).*?client_port=(\d+-\d+).*?transport=(.*)", log_text)
        if match:
            session, client_port, transport = match.groups()
            server_match = re.search(r"server_port=(\d+-\d+)", transport)
            if server_match:
                server_port = server_match.group(1)
        processes.append({
            "pid": int(pid_text),
            "url": url,
            "frequency": frequency,
            "local_ip": local_ip,
            "output": str(output_path) if output_path else "",
            "file": output_path.name if output_path else "",
            "size": size,
            "elapsed_seconds": etimes,
            "bitrate_bps": round(bitrate_bps),
            "bitrate_mbit": round(bitrate_bps / 1_000_000, 3),
            "session": session,
            "client_port": client_port,
            "server_port": server_port,
            "transport": transport,
        })
    return processes


def collect_status(config: dict, horizon_minutes: int) -> dict:
    now = int(time.time())
    horizon = now + horizon_minutes * 60
    db_path = Path(config["database"])
    recordings = []
    with sqlite3.connect(db_path) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT r.id,r.channel_id,r.title,r.status,r.start_ts,r.end_ts,r.padding_before,r.padding_after,
                   r.file_path,r.capture_start_ts,c.name AS channel_name,c.frequency
            FROM recordings r JOIN channels c ON c.id=r.channel_id
            WHERE r.status IN ('scheduled','interrupted','recording')
              AND r.start_ts-r.padding_before <= ?
              AND r.end_ts+r.padding_after >= ?
            ORDER BY r.start_ts-r.padding_before,r.id
            """,
            (horizon, now),
        ).fetchall()
    current_channels = {
        row["channel_id"]
        for row in rows
        if row["start_ts"] <= now < row["end_ts"]
    }
    for row in rows:
        if (
            row["status"] == "recording"
            and row["channel_id"] in current_channels
            and not (row["start_ts"] <= now < row["end_ts"])
        ):
            # Same-channel adjacent recordings overlap in padding and share one
            # physical stream. For the status view this should not look like two
            # different currently-airing programmes.
            continue
        item = dict(row)
        item["effective_start"] = row["start_ts"] - row["padding_before"]
        item["effective_end"] = row["end_ts"] + row["padding_after"]
        item["running_now"] = item["effective_start"] <= now <= item["effective_end"]
        item["starts_in_seconds"] = max(0, item["effective_start"] - now)
        recordings.append(item)
    streams = parse_rtsp_processes()
    total_bps = sum(stream["bitrate_bps"] for stream in streams)
    disk = shutil.disk_usage(config["recordings_dir"])
    return {
        "now": now,
        "horizon_minutes": horizon_minutes,
        "recordings": recordings,
        "streams": streams,
        "total_bitrate_bps": round(total_bps),
        "total_bitrate_mbit": round(total_bps / 1_000_000, 3),
        "disk": {
            "path": str(Path(config["recordings_dir"]).resolve()),
            "total": disk.total,
            "used": disk.used,
            "free": disk.free,
            "percent": round(disk.used / disk.total * 100, 1) if disk.total else 0,
        },
    }


def print_text(status: dict):
    print(f"Fritz!DVR Status {fmt_ts(status['now'])}")
    print(f"Gesamtbitrate: {status['total_bitrate_mbit']:.3f} Mbit/s")
    print(f"Platte: {fmt_bytes(status['disk']['free'])} frei, {status['disk']['percent']}% belegt ({status['disk']['path']})")
    print()
    print("Aktive Streams:")
    if not status["streams"]:
        print("  keine")
    for stream in status["streams"]:
        print(
            f"  PID {stream['pid']} {stream['bitrate_mbit']:.3f} Mbit/s "
            f"ip={stream['local_ip'] or '-'} freq={stream['frequency'] or '-'}MHz "
            f"client={stream['client_port'] or '-'} server={stream['server_port'] or '-'} "
            f"size={fmt_bytes(stream['size'])} file={stream['file']}"
        )
    print()
    print(f"Laufende / Start in den nächsten {status['horizon_minutes']} Minuten:")
    if not status["recordings"]:
        print("  keine")
    for row in status["recordings"]:
        marker = "läuft" if row["running_now"] else f"in {round(row['starts_in_seconds'] / 60)} min"
        print(
            f"  #{row['id']} {row['status']} {marker} "
            f"{fmt_ts(row['effective_start'])}–{fmt_ts(row['effective_end'])} "
            f"{row['channel_name']} · {row['title']}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fritz!DVR Status und Gesamtbitrate")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--horizon-minutes", type=int, default=102)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    status = collect_status(load_config(args.config), args.horizon_minutes)
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print_text(status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
