#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from zoneinfo import ZoneInfo

from fritz_epg.epg import extract_eit_sections_from_ts, parse_eit


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
LOCAL_TZ = ZoneInfo("Europe/Berlin")


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    for key in ("recordings_dir", "database"):
        value = Path(config[key]).expanduser()
        config[key] = str(value if value.is_absolute() else (path.parent / value).resolve())
    return config


def detect_fritzbox_label(fritzbox_url: str) -> str:
    parsed = urlparse(fritzbox_url)
    host = parsed.hostname or parsed.netloc or parsed.path or "FRITZ!Box"
    fallback = f"FRITZ!Box / SAT>IP ({host})"
    scheme = parsed.scheme or "http"
    for description_path in ("igddesc.xml", "rootDesc.xml", "tr64desc.xml"):
        upnp_url = f"{scheme}://{host}:49000/{description_path}"
        try:
            request = urllib.request.Request(upnp_url, headers={"User-Agent": "FritzDVR/alpha"})
            with urllib.request.urlopen(request, timeout=3) as response:
                xml_body = response.read(256 * 1024)
            root = ET.fromstring(xml_body)
            values: dict[str, str] = {}
            for element in root.iter():
                name = element.tag.rsplit("}", 1)[-1]
                if name in {"friendlyName", "modelName", "modelDescription", "manufacturer", "modelNumber"} and element.text:
                    values.setdefault(name, re.sub(r"\s+", " ", html.unescape(element.text)).strip())
            friendly = values.get("friendlyName", "")
            model = values.get("modelName") or values.get("modelDescription", "")
            manufacturer = values.get("manufacturer", "")
            if model and friendly and model.casefold() not in friendly.casefold():
                return f"{friendly} · {model}"
            if friendly:
                return friendly
            if model and manufacturer:
                return f"{manufacturer} {model}"
            if model:
                return model
        except Exception:
            pass
    try:
        request = urllib.request.Request(fritzbox_url.rstrip("/") + "/", headers={"User-Agent": "FritzDVR/alpha"})
        with urllib.request.urlopen(request, timeout=3) as response:
            body = response.read(256 * 1024).decode("utf-8", errors="replace")
    except Exception:
        return fallback
    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
    if title_match:
        title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip()
        if title:
            return title
    model_match = re.search(r"FRITZ!Box\s+[^<\"']+", body, re.IGNORECASE)
    if model_match:
        return re.sub(r"\s+", " ", html.unescape(model_match.group(0))).strip()
    return fallback


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]+", "", value)


def parse_m3u(text: str) -> list[dict]:
    channels = []
    name = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXTINF:"):
            name = line.split(",", 1)[1].strip() if "," in line else "Unbekannt"
        elif name and line.startswith("rtsp://"):
            match = re.search(r"[?&]freq=(\d+)", line)
            channels.append({"name": name, "url": line, "frequency": int(match.group(1)) if match else None})
            name = None
    return channels


def merge_satip_urls(*urls: str) -> str:
    """Combine PID filters for channels carried by the same DVB multiplex."""
    valid = [url for url in urls if url]
    if not valid:
        return ""
    pids: set[int] = set()
    for url in valid:
        match = re.search(r"([?&])pids=([^&]*)", url)
        if not match:
            continue
        for value in match.group(2).split(","):
            if value.isdigit():
                pids.add(int(value))
    if not pids:
        return valid[0]
    replacement = "pids=" + ",".join(str(pid) for pid in sorted(pids))
    if re.search(r"([?&])pids=([^&]*)", valid[0]):
        return re.sub(r"pids=[^&]*", replacement, valid[0], count=1)
    separator = "&" if "?" in valid[0] else "?"
    return valid[0] + separator + replacement


class Database:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def initialize(self):
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS channels (
                    id INTEGER PRIMARY KEY,
                    service_id INTEGER UNIQUE,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    frequency INTEGER,
                    active INTEGER NOT NULL DEFAULT 1,
                    blacklisted INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY,
                    service_id INTEGER NOT NULL,
                    event_id INTEGER NOT NULL,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    subtitle TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT '',
                    content_code INTEGER,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(service_id, event_id, start_ts)
                );
                CREATE INDEX IF NOT EXISTS idx_events_time ON events(start_ts, end_ts);
                CREATE INDEX IF NOT EXISTS idx_events_service_time ON events(service_id, start_ts);
                CREATE TABLE IF NOT EXISTS recordings (
                    id INTEGER PRIMARY KEY,
                    event_row_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
                    channel_id INTEGER NOT NULL REFERENCES channels(id),
                    title TEXT NOT NULL,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    padding_before INTEGER NOT NULL DEFAULT 120,
                    padding_after INTEGER NOT NULL DEFAULT 300,
                    priority INTEGER NOT NULL DEFAULT 0,
                    capture_start_ts INTEGER,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    file_path TEXT,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recordings_status_time ON recordings(status, start_ts);
                CREATE TABLE IF NOT EXISTS recording_rules (
                    id INTEGER PRIMARY KEY,
                    channel_id INTEGER NOT NULL REFERENCES channels(id),
                    title TEXT NOT NULL COLLATE NOCASE,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    UNIQUE(channel_id, title)
                );
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(recordings)")}
            if "priority" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
            if "capture_start_ts" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN capture_start_ts INTEGER")
            if "force_separate" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN force_separate INTEGER NOT NULL DEFAULT 0")
            channel_columns = {row["name"] for row in db.execute("PRAGMA table_info(channels)")}
            if "blacklisted" not in channel_columns:
                db.execute("ALTER TABLE channels ADD COLUMN blacklisted INTEGER NOT NULL DEFAULT 0")

    def set_meta(self, key: str, value):
        with self.connect() as db:
            db.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def get_meta(self) -> dict:
        with self.connect() as db:
            return {row["key"]: json.loads(row["value"]) for row in db.execute("SELECT key,value FROM metadata")}


def apply_recording_rules(database: Database, config: dict) -> int:
    now = int(time.time())
    with database.connect() as db:
        before = db.total_changes
        db.execute(
            """
            INSERT INTO recordings(
              event_row_id,channel_id,title,start_ts,end_ts,padding_before,padding_after,status,created_at,updated_at
            )
            SELECT e.id,c.id,e.title,e.start_ts,e.end_ts,?,?,'scheduled',?,?
            FROM recording_rules rr
            JOIN channels c ON c.id=rr.channel_id AND c.active=1 AND c.blacklisted=0
            JOIN events e ON e.service_id=c.service_id AND e.title=rr.title COLLATE NOCASE
            WHERE rr.enabled=1 AND e.end_ts>?
              AND NOT EXISTS(SELECT 1 FROM recordings r WHERE r.event_row_id=e.id AND r.status!='cancelled')
            """,
            (
                int(config["padding_before_minutes"]) * 60,
                int(config["padding_after_minutes"]) * 60,
                now, now, now,
            ),
        )
        return db.total_changes - before


def find_recording_conflicts(database: Database, tuner_count: int) -> list[dict]:
    now = int(time.time())
    with database.connect() as db:
        rows = [dict(row) for row in db.execute(
            """
            SELECT r.id,r.channel_id,r.title,r.status,r.start_ts,r.end_ts,r.padding_before,r.padding_after,r.priority,
                   c.name AS channel_name,c.frequency AS frequency
            FROM recordings r JOIN channels c ON c.id=r.channel_id
            WHERE r.status IN ('scheduled','interrupted','recording') AND r.end_ts+r.padding_after>?
            ORDER BY r.start_ts-r.padding_before,r.priority DESC,r.id
            """,
            (now,),
        )]
    if not rows:
        return []
    starts: dict[int, list[dict]] = {}
    ends: dict[int, list[dict]] = {}
    for row in rows:
        row["effective_start"] = row["start_ts"] - row["padding_before"]
        row["effective_end"] = row["end_ts"] + row["padding_after"]
        starts.setdefault(row["effective_start"], []).append(row)
        ends.setdefault(row["effective_end"], []).append(row)
    times = sorted(set(starts) | set(ends))
    active: dict[int, dict] = {}
    conflicts: list[dict] = []
    current: dict | None = None
    for index, point in enumerate(times[:-1]):
        for row in ends.get(point, []):
            active.pop(row["id"], None)
        for row in starts.get(point, []):
            active[row["id"]] = row
        next_point = times[index + 1]
        if next_point <= point:
            continue
        # Be deliberately conservative here: conflict warnings count planned
        # recordings, not the optimistic number of streams after same-frequency
        # sharing. The recorder may still merge compatible channels later, but
        # the UI should warn whenever the plan exceeds guaranteed capacity.
        active_count = len(active)
        if active_count > tuner_count:
            optimistic_streams = len({row["frequency"] if row["frequency"] is not None else row["channel_id"] for row in active.values()})
            if current is None:
                current = {
                    "start_ts": point, "end_ts": next_point,
                    "max_parallel": active_count,
                    "max_optimistic_streams": optimistic_streams,
                    "recording_ids": set(active),
                }
            else:
                current["end_ts"] = next_point
                current["max_parallel"] = max(current["max_parallel"], active_count)
                current["max_optimistic_streams"] = max(current["max_optimistic_streams"], optimistic_streams)
                current["recording_ids"].update(active)
        elif current is not None:
            conflicts.append(current)
            current = None
    if current is not None:
        conflicts.append(current)
    by_id = {row["id"]: row for row in rows}
    result = []
    for number, conflict in enumerate(conflicts, 1):
        recordings = [by_id[recording_id] for recording_id in conflict.pop("recording_ids")]
        channel_counts = {row["channel_id"]: sum(1 for other in recordings if other["channel_id"] == row["channel_id"]) for row in recordings}
        frequency_counts = {row["frequency"]: sum(1 for other in recordings if other["frequency"] == row["frequency"]) for row in recordings}
        for row in recordings:
            row["shares_tuner"] = channel_counts[row["channel_id"]] > 1
            row["shares_frequency"] = row["frequency"] is not None and frequency_counts[row["frequency"]] > 1
        recordings.sort(key=lambda row: (-row["priority"], row["effective_start"], row["id"]))
        result.append({"id": number, **conflict, "tuner_count": tuner_count, "recordings": recordings})
    return result


class SourceIpPool:
    def __init__(self, ips: list[str] | None):
        self.ips = [ip for ip in (ips or []) if ip]
        self.lock = threading.Lock()
        self.leases: dict[str, str] = {}

    @staticmethod
    def local_ip_available(ip: str) -> bool:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((ip, 0))
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def configured(self) -> bool:
        return bool(self.ips)

    def capacity(self, configured_max: int) -> int:
        if not self.ips:
            return configured_max
        available = sum(1 for ip in self.ips if self.local_ip_available(ip))
        return min(configured_max, available)

    def free_count(self) -> int:
        if not self.ips:
            return 0
        with self.lock:
            return sum(1 for ip in self.ips if ip not in self.leases and self.local_ip_available(ip))

    def reserve(self, owner: str) -> str | None:
        if not self.ips:
            return None
        with self.lock:
            for ip in self.ips:
                if ip not in self.leases and self.local_ip_available(ip):
                    self.leases[ip] = owner
                    return ip
        return None

    def release(self, ip: str | None):
        if not ip:
            return
        with self.lock:
            self.leases.pop(ip, None)

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "configured": list(self.ips),
                "leases": dict(self.leases),
                "free": [
                    ip for ip in self.ips
                    if ip not in self.leases and self.local_ip_available(ip)
                ],
            }


class EpgImporter:
    def __init__(self, config: dict, database: Database, source_pool: SourceIpPool):
        self.config = config
        self.database = database
        self.source_pool = source_pool
        self.lock = threading.Lock()
        self.process_lock = threading.Lock()
        self.processes: set[subprocess.Popen] = set()

    def fetch_playlist(self, kind: str) -> str:
        url = f"{self.config['fritzbox_url'].rstrip('/')}/dvb/m3u/{kind}.m3u"
        last_error = None
        for _ in range(4):
            try:
                with urllib.request.urlopen(url, timeout=15) as response:
                    return response.read().decode("utf-8", errors="replace")
            except Exception as error:
                last_error = error
                time.sleep(1)
        raise RuntimeError(f"Senderliste {kind} nicht abrufbar: {last_error}")

    def discover_channels(self) -> list[dict]:
        channels = []
        for kind in ("tvsd", "tvhd"):
            try:
                channels.extend(parse_m3u(self.fetch_playlist(kind)))
            except Exception:
                if kind == "tvsd":
                    raise
        by_frequency: dict[int, list[dict]] = {}
        for channel in channels:
            if channel["frequency"] is not None:
                by_frequency.setdefault(channel["frequency"], []).append(channel)

        service_maps: dict[int, dict[str, int]] = {}
        if self.source_pool.configured() and self.source_pool.snapshot()["leases"]:
            raise RuntimeError("Sendererkennung wird wegen aktiver Aufnahmen/EPG-Leases verschoben")
        for frequency, frequency_channels in by_frequency.items():
            command = [
                "ffprobe", "-v", "quiet", "-timeout", "10000000", "-show_programs",
                "-show_entries", "program=program_id:program_tags=service_name", "-of", "json",
            ]
            command.append(frequency_channels[0]["url"])
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
                payload = json.loads(result.stdout)
                service_maps[frequency] = {
                    normalize_name(program.get("tags", {}).get("service_name", "")): int(program["program_id"])
                    for program in payload.get("programs", [])
                    if program.get("program_id") is not None and program.get("tags", {}).get("service_name")
                }
            except Exception:
                service_maps[frequency] = {}

        now = int(time.time())
        used_service_ids: set[int] = set()
        with self.database.connect() as db:
            # Service IDs are unique in the EIT view. Some cable bouquets expose
            # duplicate placeholder names; only the first unambiguous match gets EPG.
            db.execute("UPDATE channels SET active=0, service_id=NULL")
            for channel in channels:
                service_id = service_maps.get(channel["frequency"], {}).get(normalize_name(channel["name"]))
                if service_id in used_service_ids:
                    service_id = None
                elif service_id is not None:
                    used_service_ids.add(service_id)
                db.execute(
                    """
                    INSERT INTO channels(service_id,name,url,frequency,active,updated_at)
                    VALUES(?,?,?,?,1,?)
                    ON CONFLICT(url) DO UPDATE SET
                      service_id=COALESCE(excluded.service_id,channels.service_id), name=excluded.name,
                      frequency=excluded.frequency, active=1, updated_at=excluded.updated_at
                    """,
                    (service_id, channel["name"], channel["url"], channel["frequency"], now),
                )
        return channels

    def capture_one_epg(self, source_url: str, target: Path, frequency: int) -> bytes:
        source_ip = self.source_pool.reserve(f"epg:{frequency}")
        if self.source_pool.configured() and source_ip is None:
            raise RuntimeError("Keine freie Quell-IP für EPG-Abruf")
        raw_target = target.with_suffix(".ts")
        log_target = target.with_suffix(".log")
        raw_target.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        command = [
            sys.executable, "-m", "fritz_epg.rtsp_dump", "--url", source_url,
            "--output", str(raw_target), "--duration", str(int(self.config["epg_capture_seconds"])),
            "--buffer-size", "8388608",
        ]
        if source_ip:
            command.extend(["--local-ip", source_ip])
        log = log_target.open("wb")
        try:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=log)
        finally:
            log.close()
        with self.process_lock:
            self.processes.add(process)
        try:
            try:
                process.wait(timeout=int(self.config["epg_capture_seconds"]) + 20)
            except subprocess.TimeoutExpired:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        finally:
            if process.poll() is None:
                process.kill()
            with self.process_lock:
                self.processes.discard(process)
            self.source_pool.release(source_ip)
        if process.returncode not in (0, -signal.SIGINT):
            raise RuntimeError(f"RTSP-EIT-Capture fehlgeschlagen: Exit {process.returncode}")
        if not raw_target.exists() or raw_target.stat().st_size < 1024:
            raise RuntimeError("RTSP-EIT-Capture hat keine verwertbaren TS-Daten geliefert")
        sections = extract_eit_sections_from_ts(raw_target.read_bytes())
        raw_target.unlink(missing_ok=True)
        if len(sections) < 1024:
            raise RuntimeError("RTSP-EIT-Capture hat keine verwertbaren EIT-Sektionen geliefert")
        target.write_bytes(sections)
        return sections

    def capture_epg(self, channels: list[dict]) -> bytes:
        sources: dict[int, str] = {}
        for channel in channels:
            if channel["frequency"] is not None:
                sources.setdefault(channel["frequency"], channel["url"])
        target_dir = Path(self.config["database"]).parent / "epg-raw"
        target_dir.mkdir(parents=True, exist_ok=True)

        def capture(item):
            frequency, url = item
            return self.capture_one_epg(url, target_dir / f"{frequency}.bin", frequency)

        chunks: list[bytes] = []
        failed: list[tuple[int, str, Exception]] = []
        # Keep EPG parallelism conservative. With a configured source-IP pool,
        # each worker reserves one currently free local IP, so a refresh cannot
        # silently disturb an active recording on the same client IP.
        workers = 2
        if self.source_pool.configured():
            workers = max(1, min(2, self.source_pool.free_count()))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="epg-tuner") as pool:
            futures = [(frequency, pool.submit(capture, (frequency, url))) for frequency, url in sources.items()]
            for frequency, future in futures:
                try:
                    chunks.append(future.result())
                except Exception as error:
                    failed.append((frequency, sources[frequency], error))
        # FRITZ!OS occasionally rejects simultaneous RTSP SETUP requests. Retry
        # failed multiplexes one by one after the parallel batch has released its tuners.
        errors: list[str] = []
        for frequency, url, first_error in failed:
            time.sleep(1)
            try:
                chunks.append(capture((frequency, url)))
            except Exception as error:
                errors.append(f"{frequency} MHz: {error} (erster Versuch: {first_error})")
        if not chunks:
            raise RuntimeError("Kein Multiplex lieferte EPG-Daten: " + "; ".join(errors))
        self.database.set_meta("epg_capture", {"multiplexes": len(chunks), "errors": errors})
        return b"".join(chunks)

    def stop(self):
        with self.process_lock:
            for process in tuple(self.processes):
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)

    def run(self) -> dict:
        if not self.lock.acquire(blocking=False):
            return {"status": "busy"}
        started = int(time.time())
        self.database.set_meta("import_status", {"state": "running", "started_at": started})
        try:
            with self.database.connect() as db:
                cached = db.execute(
                    "SELECT name,url,frequency FROM channels WHERE active=1 AND updated_at>? ORDER BY id",
                    (started - 86400,),
                ).fetchall()
            channels = [dict(row) for row in cached] if cached else self.discover_channels()
            if not channels:
                raise RuntimeError("Keine TV-Sender gefunden")
            events, stats = parse_eit(self.capture_epg(channels))
            now = int(time.time())
            with self.database.connect() as db:
                for event in events:
                    db.execute(
                        """
                        INSERT INTO events(service_id,event_id,start_ts,end_ts,title,subtitle,description,language,content_code,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(service_id,event_id,start_ts) DO UPDATE SET
                          end_ts=excluded.end_ts,title=excluded.title,subtitle=excluded.subtitle,
                          description=excluded.description,language=excluded.language,
                          content_code=excluded.content_code,updated_at=excluded.updated_at
                        """,
                        (
                            event.service_id, event.event_id, event.start_ts, event.end_ts, event.title,
                            event.subtitle, event.description, event.language, event.content_code, now,
                        ),
                    )
                db.execute("DELETE FROM events WHERE end_ts < ?", (now - 2 * 86400,))
            auto_scheduled = apply_recording_rules(self.database, self.config)
            mapped = 0
            with self.database.connect() as db:
                mapped = db.execute(
                    "SELECT COUNT(*) FROM events e JOIN channels c ON c.service_id=e.service_id WHERE c.active=1"
                ).fetchone()[0]
            result = {
                "state": "ok", "started_at": started, "finished_at": int(time.time()),
                "channels": len(channels), "mapped_events": mapped, "auto_scheduled": auto_scheduled, **stats,
            }
            self.database.set_meta("last_import", result)
            self.database.set_meta("import_status", {"state": "idle"})
            return result
        except Exception as error:
            result = {"state": "error", "started_at": started, "finished_at": int(time.time()), "error": str(error)}
            self.database.set_meta("last_import", result)
            self.database.set_meta("import_status", {"state": "idle"})
            raise
        finally:
            self.lock.release()


def safe_filename(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9._ -]+", "", value).strip().replace(" ", "_")
    return value[:100] or "aufnahme"


def build_recording_description(row: sqlite3.Row) -> str:
    start = dt.datetime.fromtimestamp(row["start_ts"], LOCAL_TZ).strftime("%d.%m.%Y %H:%M")
    end = dt.datetime.fromtimestamp(row["end_ts"], LOCAL_TZ).strftime("%H:%M")
    lines = [f"Zeitpunkt: {start}–{end}", f"Sender: {row['channel_name']}", f"Sendung: {row['title']}"]
    if row["event_subtitle"]:
        lines.append(f"Untertitel: {row['event_subtitle']}")
    if row["event_description"]:
        lines.extend(("", row["event_description"]))
    return "\n".join(lines)


def pids_from_satip_url(url: str) -> set[int]:
    values = parse_qs(urlparse(url).query).get("pids", [])
    if not values:
        return set()
    pids: set[int] = set()
    for value in values[0].split(","):
        try:
            pids.add(int(value))
        except ValueError:
            pass
    return pids


def pid_list_from_satip_url(url: str) -> list[int]:
    result: list[int] = []
    for value in parse_qs(urlparse(url).query).get("pids", [""])[0].split(","):
        try:
            result.append(int(value))
        except ValueError:
            pass
    return result


def playback_pids_from_satip_url(url: str) -> set[int]:
    pids = pid_list_from_satip_url(url)
    media_pids = [pid for pid in pids if pid not in (0, 16, 17, 18, 20)]
    if not media_pids:
        return {0}
    return {0, *media_pids}


def primary_video_pid_from_satip_url(url: str) -> int | None:
    media_pids = [pid for pid in pid_list_from_satip_url(url) if pid not in (0, 16, 17, 18, 20)]
    return media_pids[1] if len(media_pids) >= 2 else None


def primary_audio_pid_from_satip_url(url: str) -> int | None:
    media_pids = [pid for pid in pid_list_from_satip_url(url) if pid not in (0, 16, 17, 18, 20)]
    return media_pids[2] if len(media_pids) >= 3 else None


def payload_has_h264_sps(packet: bytes) -> bool:
    adaptation_control = (packet[3] >> 4) & 0x03
    pos = 4
    if adaptation_control == 3:
        if pos >= len(packet):
            return False
        pos += 1 + packet[pos]
    if adaptation_control not in (1, 3) or pos >= len(packet):
        return False
    payload = packet[pos:]
    return b"\x00\x00\x01\x67" in payload or b"\x00\x00\x00\x01\x67" in payload


def inspect_ts_health(path: Path, recording_urls: dict[int, str], max_bytes: int = 64 * 1024 * 1024) -> dict[int, dict]:
    if not path.exists() or path.stat().st_size < 188 * 1024:
        return {}
    size = path.stat().st_size
    start = max(0, size - max_bytes)
    start -= start % 188
    specs = {
        recording_id: {
            "video": primary_video_pid_from_satip_url(url),
            "audio": primary_audio_pid_from_satip_url(url),
            "video_packets": 0,
            "audio_packets": 0,
            "sps": 0,
        }
        for recording_id, url in recording_urls.items()
    }
    with path.open("rb") as source:
        source.seek(start)
        while True:
            packet = source.read(188)
            if len(packet) < 188:
                break
            if packet[0] != 0x47:
                continue
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            for item in specs.values():
                if item["video"] == pid:
                    item["video_packets"] += 1
                    if payload_has_h264_sps(packet):
                        item["sps"] += 1
                elif item["audio"] == pid:
                    item["audio_packets"] += 1
    result = {}
    for recording_id, item in specs.items():
        video_ok = item["video"] is None or (item["video_packets"] >= 50 and item["sps"] >= 1)
        audio_ok = item["audio"] is None or item["audio_packets"] >= 20
        result[recording_id] = {**item, "ok": video_ok and audio_ok}
    return result


def mpeg_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def pat_packet(service_id: int, pmt_pid: int, continuity_counter: int) -> bytes:
    section = bytearray()
    section.extend((0x00, 0xB0, 0x0D))  # table_id, section_syntax_indicator, section_length
    section.extend((0x00, 0x01))        # transport_stream_id
    section.extend((0xC1, 0x00, 0x00))  # current_next, section_number, last_section_number
    section.extend((service_id >> 8, service_id & 0xFF, 0xE0 | ((pmt_pid >> 8) & 0x1F), pmt_pid & 0xFF))
    crc = mpeg_crc32(section)
    section.extend(crc.to_bytes(4, "big"))
    payload = bytes([0x00]) + bytes(section)
    return bytes([0x47, 0x40, 0x00, 0x10 | (continuity_counter & 0x0F)]) + payload + (b"\xFF" * (184 - len(payload)))


def pmt_pid_from_satip_url(url: str) -> int | None:
    for pid in pid_list_from_satip_url(url):
        if pid not in (0, 16, 17, 18, 20):
            return pid
    return None


def run_command_logged(command: list[str], log_path: Path) -> tuple[bool, str | None]:
    with log_path.open("ab") as log:
        log.write(("$ " + " ".join(command) + "\n").encode("utf-8", "replace"))
        process = subprocess.run(command, stdout=log, stderr=log)
        log.write((f"\nexit={process.returncode}\n").encode("utf-8"))
    if process.returncode == 0:
        return True, None
    return False, f"{command[0]} exit={process.returncode}; siehe {log_path.name}"


def video_pts_bounds(path: Path) -> tuple[float, float] | None:
    command = [
        "ffprobe", "-hide_banner", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts_time",
        "-of", "csv=p=0",
        str(path),
    ]
    try:
        output = subprocess.check_output(command, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    values: list[float] = []
    for line in output.splitlines():
        value = line.split(",", 1)[0].strip()
        if not value or value == "N/A":
            continue
        try:
            values.append(float(value))
        except ValueError:
            pass
    if not values:
        return None
    return min(values), max(values)


def segment_overlap_trims(segments: list[Path]) -> list[float]:
    trims = [0.0 for _ in segments]
    previous_end: float | None = None
    for index, segment in enumerate(segments):
        bounds = video_pts_bounds(segment)
        if bounds is None:
            previous_end = None
            continue
        start, end = bounds
        if index > 0 and previous_end is not None and start < previous_end:
            trims[index] = round(previous_end - start, 3)
        previous_end = max(previous_end if previous_end is not None else end, end)
    return trims


def clean_join_ts_segments(
    segments: list[Path],
    output_path: Path,
    recording_url: str,
    service_id: int | None,
    service_name: str,
) -> tuple[bool, str | None]:
    """Join TS parts by decoding/normalizing and muxing back to MPEG-TS.

    This intentionally follows the `_clean.ts` test variant: first normalize
    the video/audio timeline into an intermediate Matroska file, then remux to
    MPEG-TS.  A direct byte join keeps H.264 decoder state breaks at segment
    boundaries; a copy-remux keeps those bitstream problems as well.
    """
    if not segments:
        return False, "keine Segmente"
    log_path = output_path.with_suffix(".join.log")
    intermediate = output_path.with_suffix(".joining.mkv")
    joining_ts = output_path.with_suffix(".joining.ts")
    for path in (intermediate, joining_ts):
        path.unlink(missing_ok=True)

    command = ["ffmpeg", "-nostdin", "-hide_banner", "-y"]
    for segment in segments:
        command.extend(["-fflags", "+genpts", "-err_detect", "ignore_err", "-i", str(segment)])

    trims = segment_overlap_trims(segments)
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for index in range(len(segments)):
        trim = trims[index]
        filter_parts.append(f"[{index}:v:0]trim=start={trim:.3f},setpts=PTS-STARTPTS[v{index}]")
        filter_parts.append(f"[{index}:a:0]atrim=start={trim:.3f},asetpts=PTS-STARTPTS[a{index}]")
        concat_inputs.extend((f"[v{index}]", f"[a{index}]"))
    filter_complex = ";".join(filter_parts) + ";" + "".join(concat_inputs) + f"concat=n={len(segments)}:v=1:a=1[outv][outa]"

    command.extend([
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-c:a", "aac", "-b:a", "128k",
        "-map_metadata", "-1", "-metadata", "title=",
        str(intermediate),
    ])
    ok, error = run_command_logged(command, log_path)
    if not ok:
        intermediate.unlink(missing_ok=True)
        return False, error

    video_pid = primary_video_pid_from_satip_url(recording_url)
    audio_pid = primary_audio_pid_from_satip_url(recording_url)
    remux = [
        "ffmpeg", "-nostdin", "-hide_banner", "-y",
        "-i", str(intermediate),
        "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy",
        "-mpegts_flags", "+resend_headers",
        "-metadata", f"service_name={service_name}",
        "-metadata", "service_provider=FritzDVR",
    ]
    if service_id:
        remux.extend(["-mpegts_service_id", str(service_id)])
    if video_pid is not None:
        remux.extend(["-streamid", f"0:{video_pid}"])
    if audio_pid is not None:
        remux.extend(["-streamid", f"1:{audio_pid}"])
    remux.append(str(joining_ts))

    ok, error = run_command_logged(remux, log_path)
    intermediate.unlink(missing_ok=True)
    if not ok:
        joining_ts.unlink(missing_ok=True)
        return False, error
    if not joining_ts.exists() or joining_ts.stat().st_size <= 100_000:
        joining_ts.unlink(missing_ok=True)
        return False, "normalisierte TS-Ausgabe ist leer"
    joining_ts.replace(output_path)
    return True, None


def byte_join_ts_segments(segments: list[Path], output_path: Path) -> tuple[bool, str | None]:
    joined_file = output_path.with_suffix(".joining.ts")
    try:
        with joined_file.open("wb") as target:
            for segment in segments:
                with segment.open("rb") as source:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
    except OSError as error:
        joined_file.unlink(missing_ok=True)
        return False, str(error)
    if joined_file.exists() and joined_file.stat().st_size > 100_000:
        joined_file.replace(output_path)
        return True, None
    joined_file.unlink(missing_ok=True)
    return False, "leere Ausgabedatei"


@dataclass
class ActiveRecording:
    recording_id: int
    recording_ids: list[int]
    channel_id: int
    frequency: int | None
    title: str
    url: str
    recording_urls: dict[int, str]
    local_ip: str | None
    final_path: Path
    deadline: int
    capture_start_ts: int
    description: str
    force_separate: bool = False
    process: subprocess.Popen | None = None
    current_segment: Path | None = None
    segments: list[Path] = field(default_factory=list)
    attempt: int = 0
    next_retry: int = 0
    process_started_at: int = 0
    stop_sent_at: int = 0
    output_confirmed: bool = False
    last_output_size: int = 0
    last_output_growth_at: int = 0
    last_health_check_at: int = 0
    health_failures: dict[int, int] = field(default_factory=dict)


class Recorder:
    def __init__(self, config: dict, database: Database, source_pool: SourceIpPool, mark_interrupted_on_start: bool = True):
        self.config = config
        self.database = database
        self.source_pool = source_pool
        self.processes: dict[int, ActiveRecording] = {}
        self.lock = threading.Lock()
        self.last_spawn_at = 0
        Path(config["recordings_dir"]).mkdir(parents=True, exist_ok=True)
        if mark_interrupted_on_start:
            with self.database.connect() as db:
                db.execute("UPDATE recordings SET status='interrupted', error='Dienst wurde neu gestartet', updated_at=? WHERE status='recording'", (int(time.time()),))

    def max_parallel_recordings(self) -> int:
        return self.source_pool.capacity(int(self.config["max_parallel_recordings"]))

    def next_source_ip(self) -> str | None:
        if not self.source_pool.configured():
            return None
        return self.source_pool.reserve("recording")

    def tick(self):
        now = int(time.time())
        with self.lock:
            finished: list[int] = []
            for recording_id, active in list(self.processes.items()):
                process = active.process
                if process is not None and process.poll() is None:
                    output_size = 0
                    if active.current_segment is not None and active.current_segment.exists():
                        output_size = active.current_segment.stat().st_size
                    has_output = output_size > 0
                    if output_size > active.last_output_size:
                        active.last_output_size = output_size
                        active.last_output_growth_at = now
                    if has_output and not active.output_confirmed:
                        active.output_confirmed = True
                        with self.database.connect() as db:
                            db.execute(
                                f"UPDATE recordings SET error=NULL,updated_at=? WHERE id IN ({','.join('?' for _ in active.recording_ids)})",
                                (now, *active.recording_ids),
                            )
                    if (
                        has_output
                        and not active.force_separate
                        and len(active.recording_ids) > 1
                        and active.current_segment is not None
                        and now - active.process_started_at >= 25
                        and now - active.last_health_check_at >= 30
                    ):
                        active.last_health_check_at = now
                        self.check_active_health(active, now)
                    no_output = (
                        now - active.process_started_at >= 30
                        and not has_output
                    )
                    stalled_output = (
                        active.output_confirmed
                        and now - active.last_output_growth_at >= 120
                    )
                    if (no_output or stalled_output) and not active.stop_sent_at:
                        process.send_signal(signal.SIGINT)
                        active.stop_sent_at = now
                    elif now >= active.deadline and not active.stop_sent_at:
                        process.send_signal(signal.SIGINT)
                        active.stop_sent_at = now
                    elif active.stop_sent_at and now - active.stop_sent_at >= 10:
                        process.kill()
                    continue
                if process is not None:
                    self.keep_segment(active)
                    active.process = None
                    active.current_segment = None
                    active.stop_sent_at = 0
                    if now < active.deadline:
                        active.next_retry = now + 5
                        with self.database.connect() as db:
                            db.execute(
                                f"UPDATE recordings SET error=?,updated_at=? WHERE id IN ({','.join('?' for _ in active.recording_ids)})",
                                (f"RTSP unterbrochen; Wiederverbindung {active.attempt} läuft", now, *active.recording_ids),
                            )
                if now >= active.deadline:
                    threading.Thread(target=self.finish, args=(active,), name=f"recording-finalize-{recording_id}").start()
                    finished.append(recording_id)
                elif active.process is None and now >= active.next_retry and now - self.last_spawn_at >= 3:
                    self.spawn_segment(active)
            for recording_id in finished:
                self.processes.pop(recording_id, None)
            with self.database.connect() as db:
                rows = db.execute(
                    """
                    SELECT r.*, c.url, c.frequency AS channel_frequency, c.name AS channel_name,
                           COALESCE(e.subtitle,'') AS event_subtitle,COALESCE(e.description,'') AS event_description
                    FROM recordings r JOIN channels c ON c.id=r.channel_id
                    LEFT JOIN events e ON e.id=r.event_row_id
                    WHERE r.status IN ('scheduled','interrupted')
                      AND r.start_ts-r.padding_before <= ? AND r.end_ts+r.padding_after > ?
                    ORDER BY r.priority DESC,r.start_ts
                    """,
                    (now, now),
                ).fetchall()
            for row in rows:
                shared_channel = (
                    not row["force_separate"]
                    and any(
                        active.frequency == row["channel_frequency"] and not active.force_separate
                        for active in self.processes.values()
                    )
                )
                spawn_ready = now - self.last_spawn_at >= 3
                if shared_channel or (spawn_ready and len(self.processes) < self.max_parallel_recordings()):
                    self.start(row)
            with self.database.connect() as db:
                db.execute(
                    "UPDATE recordings SET status='missed',error='Aufnahmezeit verpasst',updated_at=? WHERE status='scheduled' AND end_ts+padding_after<=?",
                    (now, now),
                )

    def start(self, row: sqlite3.Row):
        shared = None if row["force_separate"] else next(
            (
                active for active in self.processes.values()
                if active.frequency == row["channel_frequency"] and not active.force_separate
            ),
            None,
        )
        if shared is not None:
            if row["id"] not in shared.recording_ids:
                shared.recording_ids.append(row["id"])
                shared.recording_urls[row["id"]] = row["url"]
            shared.deadline = max(shared.deadline, row["end_ts"] + row["padding_after"])
            event_description = build_recording_description(row)
            if event_description not in shared.description:
                shared.description += "\n\n" + event_description
            merged_url = merge_satip_urls(shared.url, row["url"])
            if merged_url != shared.url:
                shared.url = merged_url
                if shared.process is not None and shared.process.poll() is None and not shared.stop_sent_at:
                    shared.process.send_signal(signal.SIGINT)
                    shared.stop_sent_at = int(time.time())
            with self.database.connect() as db:
                db.execute(
                    "UPDATE recordings SET status='recording',file_path=?,capture_start_ts=?,error=?,updated_at=? WHERE id=?",
                    (
                        str(shared.final_path), shared.capture_start_ts, "Gemeinsame Aufnahme mit weiterer Sendung desselben Senders",
                        int(time.time()), row["id"],
                    ),
                )
            return
        local_ip = self.next_source_ip()
        if self.source_pool.configured() and local_ip is None:
            return
        # Request only the PIDs needed by the recordings currently sharing this
        # stream. Asking the FRITZ!Box for a whole multiplex can exceed what it
        # actually delivers; in practice later AV PIDs may be missing although
        # they are present in the URL.
        capture_url = row["url"]
        start = dt.datetime.fromtimestamp(row["start_ts"], LOCAL_TZ).strftime("%Y-%m-%d_%H-%M")
        base = f"{start}_{safe_filename(row['channel_name'])}_{safe_filename(row['title'])}.ts"
        resumed_segments: list[Path] = []
        resumed_attempt = 0
        if row["status"] == "interrupted" and row["file_path"] and Path(row["file_path"]).suffix.lower() == ".ts":
            previous_path = Path(row["file_path"])
            candidates = sorted(previous_path.parent.glob(previous_path.stem + ".part*.ts"))
            resumed_segments = [path for path in candidates if path.stat().st_size > 100_000]
            if resumed_segments and not previous_path.exists():
                final_path = previous_path
                numbers = [re.search(r"\.part(\d+)\.ts$", path.name) for path in resumed_segments]
                resumed_attempt = max((int(match.group(1)) for match in numbers if match), default=0)
            else:
                resumed_segments = []
                final_path = Path(self.config["recordings_dir"]) / base
        else:
            final_path = Path(self.config["recordings_dir"]) / base
        counter = 2
        if not resumed_segments:
            while final_path.exists() or list(final_path.parent.glob(final_path.stem + ".part*.ts")):
                final_path = Path(self.config["recordings_dir"]) / f"{Path(base).stem}_{counter}.ts"
                counter += 1
        now = int(time.time())
        active = ActiveRecording(
            recording_id=row["id"], recording_ids=[row["id"]], channel_id=row["channel_id"],
            frequency=row["channel_frequency"],
            title=row["title"], url=capture_url, local_ip=local_ip, final_path=final_path,
            recording_urls={row["id"]: row["url"]},
            deadline=row["end_ts"] + row["padding_after"], capture_start_ts=row["capture_start_ts"] or now, next_retry=now,
            description=build_recording_description(row),
            force_separate=bool(row["force_separate"]),
            segments=resumed_segments, attempt=resumed_attempt,
        )
        self.processes[row["id"]] = active
        self.spawn_segment(active)
        with self.database.connect() as db:
            db.execute(
                "UPDATE recordings SET status='recording',file_path=?,capture_start_ts=?,error=NULL,updated_at=? WHERE id=?",
                (str(final_path), active.capture_start_ts, now, row["id"]),
            )

    def spawn_segment(self, active: ActiveRecording):
        active.attempt += 1
        segment = active.final_path.with_name(f"{active.final_path.stem}.part{active.attempt:03d}.ts")
        remaining = max(1, active.deadline - int(time.time()))
        command = [
            sys.executable, "-m", "fritz_epg.rtsp_dump", "--url", active.url,
            "--output", str(segment), "--duration", str(remaining), "--buffer-size", "8388608",
        ]
        if active.local_ip:
            command.extend(["--local-ip", active.local_ip])
        log_path = segment.with_suffix(".log")
        log = log_path.open("wb")
        try:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=log)
        finally:
            log.close()
        active.process = process
        self.last_spawn_at = int(time.time())
        active.current_segment = segment
        active.process_started_at = int(time.time())
        active.stop_sent_at = 0
        active.output_confirmed = False
        active.last_output_size = 0
        active.last_output_growth_at = active.process_started_at

    def check_active_health(self, active: ActiveRecording, now: int):
        segment = active.current_segment
        if segment is None:
            return
        health = inspect_ts_health(segment, active.recording_urls)
        if not health:
            return
        bad_ids = []
        for recording_id, item in health.items():
            if item["ok"]:
                active.health_failures[recording_id] = 0
                continue
            failures = active.health_failures.get(recording_id, 0) + 1
            active.health_failures[recording_id] = failures
            if failures >= 2:
                bad_ids.append(recording_id)
        for recording_id in bad_ids:
            if recording_id in active.recording_ids:
                self.fallback_to_separate_stream(active, recording_id, health.get(recording_id, {}), now)

    def fallback_to_separate_stream(self, active: ActiveRecording, recording_id: int, health: dict, now: int):
        if len(active.recording_ids) <= 1:
            with self.database.connect() as db:
                db.execute(
                    "UPDATE recordings SET error=?,updated_at=? WHERE id=?",
                    (f"Streamprüfung problematisch: {health}", now, recording_id),
                )
            return
        with self.database.connect() as db:
            row = db.execute(
                """
                SELECT r.*, c.url, c.frequency AS channel_frequency, c.name AS channel_name,
                       COALESCE(e.subtitle,'') AS event_subtitle,COALESCE(e.description,'') AS event_description
                FROM recordings r JOIN channels c ON c.id=r.channel_id
                LEFT JOIN events e ON e.id=r.event_row_id
                WHERE r.id=?
                """,
                (recording_id,),
            ).fetchone()
        if row is None or row["end_ts"] + row["padding_after"] <= now:
            return
        local_ip = self.next_source_ip()
        if self.source_pool.configured() and local_ip is None:
            with self.database.connect() as db:
                db.execute(
                    "UPDATE recordings SET error=?,updated_at=? WHERE id=?",
                    ("Streamprüfung fehlgeschlagen; kein freier Tuner/IP für separaten Fallback", now, recording_id),
                )
            return

        # Detach the unhealthy recording from the shared stream.
        active.recording_ids = [item for item in active.recording_ids if item != recording_id]
        active.recording_urls.pop(recording_id, None)
        active.health_failures.pop(recording_id, None)
        if active.recording_ids and active.recording_id == recording_id:
            self.processes.pop(recording_id, None)
            active.recording_id = active.recording_ids[0]
            self.processes[active.recording_id] = active
        active.description += f"\n\nAufnahme {recording_id} wegen Streamprüfung in separaten Senderstream verschoben."
        merged_url = merge_satip_urls(*active.recording_urls.values()) if active.recording_urls else active.url
        if merged_url != active.url:
            active.url = merged_url
            if active.process is not None and active.process.poll() is None and not active.stop_sent_at:
                active.process.send_signal(signal.SIGINT)
                active.stop_sent_at = now

        start = dt.datetime.fromtimestamp(row["start_ts"], LOCAL_TZ).strftime("%Y-%m-%d_%H-%M")
        base = f"{start}_{safe_filename(row['channel_name'])}_{safe_filename(row['title'])}_separat.ts"
        final_path = Path(self.config["recordings_dir"]) / base
        counter = 2
        while final_path.exists() or list(final_path.parent.glob(final_path.stem + ".part*.ts")):
            final_path = Path(self.config["recordings_dir"]) / f"{Path(base).stem}_{counter}.ts"
            counter += 1
        separate = ActiveRecording(
            recording_id=recording_id, recording_ids=[recording_id], channel_id=row["channel_id"],
            frequency=row["channel_frequency"], title=row["title"], url=row["url"],
            recording_urls={recording_id: row["url"]}, local_ip=local_ip, final_path=final_path,
            deadline=row["end_ts"] + row["padding_after"], capture_start_ts=now, next_retry=now,
            description=build_recording_description(row) + f"\n\nSeparater Fallback nach Streamprüfung: {health}",
            force_separate=True,
        )
        self.processes[recording_id] = separate
        self.spawn_segment(separate)
        with self.database.connect() as db:
            db.execute(
                "UPDATE recordings SET file_path=?,capture_start_ts=?,error=?,updated_at=? WHERE id=?",
                (
                    str(final_path), now,
                    f"Separater Senderstream nach Streamprüfung gestartet ({health})",
                    now, recording_id,
                ),
            )

    @staticmethod
    def keep_segment(active: ActiveRecording):
        segment = active.current_segment
        if segment and segment.exists() and segment.stat().st_size > 100_000:
            active.segments.append(segment)
        elif segment:
            segment.unlink(missing_ok=True)

    def finish(self, active: ActiveRecording):
        now = int(time.time())
        segments = [path for path in active.segments if path.exists() and path.stat().st_size > 100_000]
        status, error = "failed", "Keine verwertbaren Aufnahmesegmente"
        if segments:
            join_method = "byte"
            if len(segments) == 1:
                join_ok, join_error = byte_join_ts_segments(segments, active.final_path)
            elif len(active.recording_ids) == 1:
                overlap_trims = segment_overlap_trims(segments)
                has_overlap = any(trim >= 0.5 for trim in overlap_trims[1:])
                with self.database.connect() as db:
                    row = db.execute(
                        """
                        SELECT c.url,c.service_id,c.name AS channel_name
                        FROM recordings r JOIN channels c ON c.id=r.channel_id
                        WHERE r.id=?
                        """,
                        (active.recording_ids[0],),
                    ).fetchone()
                if row is not None and has_overlap:
                    join_method = "clean"
                    join_ok, join_error = clean_join_ts_segments(
                        segments,
                        active.final_path,
                        row["url"],
                        int(row["service_id"] or 0),
                        row["channel_name"] or active.title,
                    )
                    if not join_ok:
                        fallback_ok, fallback_error = byte_join_ts_segments(segments, active.final_path)
                        if fallback_ok:
                            join_ok = True
                            join_error = f"Clean-Join fehlgeschlagen ({join_error}); Byte-Join-Fallback verwendet"
                            join_method = "byte-fallback"
                        else:
                            join_error = f"Clean-Join fehlgeschlagen ({join_error}); Byte-Join-Fallback fehlgeschlagen ({fallback_error})"
                else:
                    join_ok, join_error = byte_join_ts_segments(segments, active.final_path)
            else:
                # Shared multiplex recordings deliberately keep the complete TS
                # with all requested programs.  The clean join path decodes only
                # one video/audio pair and would destroy the other channels.
                join_ok, join_error = byte_join_ts_segments(segments, active.final_path)
            if join_ok:
                for segment in segments:
                    segment.unlink(missing_ok=True)
                status = "completed"
                interruptions = len(segments) - 1
                if join_method == "clean" and interruptions:
                    error = f"{interruptions} RTSP-Unterbrechung(en) per Clean-TS-Join normalisiert verbunden"
                elif join_method == "byte-fallback":
                    error = join_error
                else:
                    error = f"{interruptions} RTSP-Unterbrechung(en) automatisch verbunden" if interruptions else None
            else:
                error = f"Segmente konnten nicht verbunden werden: {join_error or 'leere Ausgabedatei'}"
        if status == "completed":
            for log_path in active.final_path.parent.glob(active.final_path.stem + ".part*.log"):
                log_path.unlink(missing_ok=True)
        with self.database.connect() as db:
            db.execute(
                f"UPDATE recordings SET status=?,error=?,updated_at=? WHERE id IN ({','.join('?' for _ in active.recording_ids)})",
                (status, error, now, *active.recording_ids),
            )
        self.source_pool.release(active.local_ip)

    def restart(self, recording_id: int) -> int | None:
        """Finalize one active capture and schedule a fresh file for the same event."""
        with self.lock:
            active = next(
                (item for item in self.processes.values() if recording_id in item.recording_ids),
                None,
            )
            if active is None:
                return None
            process = active.process
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            if active.current_segment is not None:
                self.keep_segment(active)
            active.process = None
            active.current_segment = None
            self.processes.pop(active.recording_id, None)
            self.finish(active)

            now = int(time.time())
            with self.database.connect() as db:
                old = db.execute(
                    """
                    SELECT event_row_id,channel_id,title,start_ts,end_ts,padding_before,padding_after,priority
                    FROM recordings WHERE id=?
                    """,
                    (recording_id,),
                ).fetchone()
                if old is None or old["end_ts"] + old["padding_after"] <= now:
                    return None
                cursor = db.execute(
                    """
                    INSERT INTO recordings(
                      event_row_id,channel_id,title,start_ts,end_ts,padding_before,padding_after,
                      status,priority,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,'scheduled',?,?,?)
                    """,
                    (
                        old["event_row_id"], old["channel_id"], old["title"], old["start_ts"], old["end_ts"],
                        old["padding_before"], old["padding_after"], old["priority"], now, now,
                    ),
                )
                return int(cursor.lastrowid)

    def stop_all(self):
        with self.lock:
            running = []
            for active in self.processes.values():
                if active.process is not None and active.process.poll() is None:
                    active.process.send_signal(signal.SIGINT)
                    running.append(active.process)
            deadline = time.monotonic() + 8
            for process in running:
                remaining = max(0, deadline - time.monotonic())
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    process.kill()


class Service:
    def __init__(self, config: dict, worker_enabled: bool = True):
        self.config = config
        self.hardware_label = config.get("hardware_label") or detect_fritzbox_label(config["fritzbox_url"])
        self.worker_enabled = worker_enabled
        self.database = Database(config["database"])
        self.source_pool = SourceIpPool(config.get("recording_source_ips") or [])
        self.recorder = Recorder(config, self.database, self.source_pool, mark_interrupted_on_start=worker_enabled)
        self.importer = EpgImporter(config, self.database, self.source_pool)
        self.stop_event = threading.Event()
        if worker_enabled:
            self.database.set_meta("import_status", {"state": "idle"})

    def background(self):
        if not self.worker_enabled:
            return
        interval = int(self.config["import_interval_hours"] * 3600)
        meta = self.database.get_meta()
        last_finished = meta.get("last_import", {}).get("finished_at", 0)
        next_import = max(int(time.time()) + 5, last_finished + interval) if last_finished else int(time.time()) + 1
        import_thread: threading.Thread | None = None
        handled_manual_import = int(meta.get("manual_import_requested_at", 0) or 0)
        while not self.stop_event.wait(2):
            self.recorder.tick()
            if import_thread is not None and not import_thread.is_alive():
                last = self.database.get_meta().get("last_import", {})
                next_import = int(time.time()) + (interval if last.get("state") == "ok" else 900)
                import_thread = None
            meta = self.database.get_meta()
            manual_requested = int(meta.get("manual_import_requested_at", 0) or 0)
            manual_due = manual_requested > handled_manual_import
            if (manual_due or time.time() >= next_import) and import_thread is None and not self.importer.lock.locked():
                now = int(time.time())
                with self.database.connect() as db:
                    imminent = db.execute(
                        """
                        SELECT 1 FROM recordings
                        WHERE status IN ('scheduled','interrupted','recording')
                          AND start_ts-padding_before < ? AND end_ts+padding_after > ?
                        LIMIT 1
                        """,
                        (now + 600, now),
                    ).fetchone()
                if not manual_due and (imminent or (self.source_pool.configured() and self.source_pool.free_count() <= 0)):
                    next_import = now + 900
                else:
                    handled_manual_import = max(handled_manual_import, manual_requested)
                    import_thread = threading.Thread(target=self._background_import, name="epg-import", daemon=True)
                    import_thread.start()

    def _background_import(self):
        try:
            self.importer.run()
        except Exception as error:
            print(f"EPG import failed: {error}", flush=True)

    def shutdown(self):
        self.stop_event.set()
        if self.worker_enabled:
            self.importer.stop()
            self.recorder.stop_all()


class ApiHandler(SimpleHTTPRequestHandler):
    service: Service

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}", flush=True)

    def json_response(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def public_host(self) -> str:
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host")
        fallback = f"localhost:{self.service.config['port']}"
        if not host or not re.fullmatch(r"[A-Za-z0-9.:[\]-]+", host):
            return fallback
        return host

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def recording_path(self, request_path: str) -> Path | None:
        root = Path(self.service.config["recordings_dir"]).resolve()
        relative = unquote(request_path.removeprefix("/recordings/")).lstrip("/")
        if not relative:
            return None
        candidate = (root / relative).resolve()
        if candidate.parent != root or not candidate.is_file() or candidate.suffix.lower() not in (".mkv", ".ts"):
            return None
        return candidate

    def serve_recording(self, path: Path, head_only: bool = False):
        size = path.stat().st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range", "")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match:
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            elif last:
                start = max(0, size - int(last))
            if start >= size or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1
        self.send_response(status)
        content_type = "video/mp2t" if path.suffix.lower() == ".ts" else "video/x-matroska"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(path.name)}")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        with path.open("rb") as source:
            source.seek(start)
            remaining = length
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def serve_recording_sequence(self, paths: list[Path], filename: str, content_type: str, head_only: bool = False):
        paths = [path for path in paths if path.is_file()]
        if not paths:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        sizes = [path.stat().st_size for path in paths]
        total = sum(sizes)
        start, end = 0, total - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range", "")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match:
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), total - 1) if last else total - 1
            elif last:
                start = max(0, total - int(last))
            if total <= 0 or start >= total or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1 if total else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(filename)}")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if head_only:
            return

        offset = 0
        remaining_start = start
        remaining = length
        try:
            for path, size in zip(paths, sizes):
                file_start = offset
                file_end = offset + size - 1
                offset += size
                if remaining <= 0 or file_end < remaining_start:
                    continue
                local_start = max(0, remaining_start - file_start)
                with path.open("rb") as source:
                    source.seek(local_start)
                    local_remaining = min(size - local_start, remaining)
                    while local_remaining > 0:
                        chunk = source.read(min(1024 * 1024, local_remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        written = len(chunk)
                        local_remaining -= written
                        remaining -= written
        except (BrokenPipeError, ConnectionResetError):
            pass

    def recordings_index(self):
        root = Path(self.service.config["recordings_dir"]).resolve()
        files = sorted(
            (*root.glob("*.mkv"), *root.glob("*.ts")),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        with self.service.database.connect() as db:
            ids = {str(Path(row["file_path"]).resolve()): row["id"] for row in db.execute("SELECT id,file_path FROM recordings WHERE file_path IS NOT NULL")}
        rows = []
        for path in files:
            recording_id = ids.get(str(path.resolve()))
            playlist = f'<a href="/api/recordings/{recording_id}/playlist.m3u">M3U für VLC/MPV</a>' if recording_id else ""
            rows.append(
                f'<li><a href="/recordings/{quote(path.name)}">{html.escape(path.name)}</a> '
                f'<small>{path.stat().st_size / 1024 / 1024:.1f} MB</small> {playlist}</li>'
            )
        body = (
            "<!doctype html><html lang=de><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<title>Aufnahmen</title><style>body{font:16px system-ui;max-width:1000px;margin:40px auto;padding:0 20px;"
            "background:#0b0e12;color:#f3f5f7}a{color:#75f0a4}li{margin:14px 0}small{color:#97a4b2;margin:0 12px}</style>"
            f"<h1>Aufnahmen</h1><p><a href='/'>← Zum EPG</a></p><ul>{''.join(rows)}</ul></html>"
        ).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def playlist_response(self, recording_id: int):
        with self.service.database.connect() as db:
            row = db.execute(
                "SELECT title,file_path,start_ts,end_ts,padding_before,padding_after,status FROM recordings WHERE id=?",
                (recording_id,),
            ).fetchone()
        if not row or not row["file_path"]:
            self.json_response({"error": "Aufnahmedatei nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        path = Path(row["file_path"]).resolve()
        root = Path(self.service.config["recordings_dir"]).resolve()
        parts = sorted(path.parent.glob(path.stem + ".part*" + path.suffix)) if path.parent == root else []
        if path.parent != root or (not path.is_file() and not parts):
            self.json_response({"error": "Aufnahmedatei nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        host = self.public_host()
        stream_suffix = path.suffix.lower() if path.suffix.lower() in (".mkv", ".ts") else ".ts"
        stream_url = f"http://{host}/api/recordings/{recording_id}/stream{stream_suffix}"
        duration = row["end_ts"] + row["padding_after"] - (row["start_ts"] - row["padding_before"])
        body = f"#EXTM3U\n#EXTINF:{duration},{row['title']}\n{stream_url}\n".encode("utf-8")
        filename = safe_filename(row["title"]) + ".m3u"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def mobile_playlist_response(self, recording_id: int):
        with self.service.database.connect() as db:
            row = db.execute(
                "SELECT title,file_path,start_ts,end_ts,padding_before,padding_after FROM recordings WHERE id=?",
                (recording_id,),
            ).fetchone()
        if not row or not row["file_path"]:
            self.json_response({"error": "Aufnahmedatei nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        path = Path(row["file_path"]).resolve()
        root = Path(self.service.config["recordings_dir"]).resolve()
        parts = sorted(path.parent.glob(path.stem + ".part*" + path.suffix)) if path.parent == root else []
        if path.parent != root or (not path.is_file() and not parts):
            self.json_response({"error": "Aufnahmedatei nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        host = self.public_host()
        stream_url = f"http://{host}/api/recordings/{recording_id}/mobile.mp4"
        duration = row["end_ts"] + row["padding_after"] - (row["start_ts"] - row["padding_before"])
        body = f"#EXTM3U\n#EXTINF:{duration},{row['title']} mobil\n{stream_url}\n".encode("utf-8")
        filename = safe_filename(row["title"]) + "_mobil.m3u"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def mobile_stream_response(self, recording_id: int, head_only: bool = False):
        with self.service.database.connect() as db:
            row = db.execute(
                "SELECT title,file_path FROM recordings WHERE id=?",
                (recording_id,),
            ).fetchone()
        if not row or not row["file_path"]:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path = Path(row["file_path"]).resolve()
        root = Path(self.service.config["recordings_dir"]).resolve()
        if path.parent != root:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        filename = safe_filename(row["title"]) + "_mobil.mp4"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return

        stream_suffix = path.suffix.lower() if path.suffix.lower() in (".mkv", ".ts") else ".ts"
        source_url = f"http://127.0.0.1:{self.service.config['port']}/api/recordings/{recording_id}/stream{stream_suffix}"
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-fflags", "+genpts", "-analyzeduration", "5000000", "-probesize", "10000000",
            "-i", source_url,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", "yadif=mode=send_frame:parity=auto:deint=interlaced,scale=w=-2:h='min(576,ih)':force_original_aspect_ratio=decrease",
            "-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency",
            "-crf", "30", "-maxrate", "2000k", "-bufsize", "4000k", "-tag:v", "hvc1",
            "-c:a", "libopus", "-b:a", "64k", "-vbr", "on", "-compression_level", "10", "-application", "audio", "-ac", "2",
            "-map_metadata", "-1",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "pipe:1",
        ]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while process.stdout:
                chunk = process.stdout.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            process.terminate()
        finally:
            if process.stdout:
                process.stdout.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    def recording_status_payload(self) -> dict:
        now = int(time.time())
        horizon = now + 102 * 60
        with self.service.database.connect() as db:
            rows = db.execute(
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
        recordings = []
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
                continue
            recordings.append({
                **dict(row),
                "effective_start": row["start_ts"] - row["padding_before"],
                "effective_end": row["end_ts"] + row["padding_after"],
                "running_now": row["start_ts"] - row["padding_before"] <= now <= row["end_ts"] + row["padding_after"],
                "starts_in_seconds": max(0, row["start_ts"] - row["padding_before"] - now),
            })

        streams = []
        total_bps = 0.0
        with self.service.recorder.lock:
            active_items = list(self.service.recorder.processes.values())
        if not active_items:
            try:
                from fritz_epg.status import parse_rtsp_processes
                for stream in parse_rtsp_processes():
                    streams.append({
                        "recording_id": None,
                        "recording_ids": [],
                        "title": stream.get("file") or "rtsp_dump",
                        "frequency": stream.get("frequency"),
                        "local_ip": stream.get("local_ip") or "",
                        "pid": stream.get("pid"),
                        "session": stream.get("session") or "",
                        "client_port": stream.get("client_port") or "",
                        "server_port": stream.get("server_port") or "",
                        "transport": stream.get("transport") or "",
                        "url": stream.get("url") or "",
                        "segment": stream.get("output") or "",
                        "segment_size": stream.get("size") or 0,
                        "elapsed_seconds": stream.get("elapsed_seconds") or 0,
                        "bitrate_bps": stream.get("bitrate_bps") or 0,
                        "bitrate_mbit": stream.get("bitrate_mbit") or 0,
                        "deadline": None,
                    })
                    total_bps += float(stream.get("bitrate_bps") or 0)
            except Exception:
                streams = []
                total_bps = 0.0
        for active in active_items:
            segment = active.current_segment
            size = segment.stat().st_size if segment and segment.exists() else 0
            elapsed = max(1, now - (active.process_started_at or now))
            bitrate_bps = (size * 8) / elapsed if size else 0.0
            total_bps += bitrate_bps
            log_text = ""
            if segment:
                try:
                    log_text = segment.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    log_text = ""
            client_port = server_port = session = transport = ""
            match = re.search(r"session=([^ ]+).*?client_port=(\d+-\d+).*?transport=(.*)", log_text)
            if match:
                session, client_port, transport = match.groups()
                server_match = re.search(r"server_port=(\d+-\d+)", transport)
                if server_match:
                    server_port = server_match.group(1)
            streams.append({
                "recording_id": active.recording_id,
                "recording_ids": active.recording_ids,
                "title": active.title,
                "frequency": active.frequency,
                "local_ip": active.local_ip or "",
                "pid": active.process.pid if active.process else None,
                "session": session,
                "client_port": client_port,
                "server_port": server_port,
                "transport": transport,
                "url": active.url,
                "segment": str(segment) if segment else "",
                "segment_size": size,
                "elapsed_seconds": elapsed,
                "bitrate_bps": round(bitrate_bps),
                "bitrate_mbit": round(bitrate_bps / 1_000_000, 3),
                "deadline": active.deadline,
            })
        disk = shutil.disk_usage(self.service.config["recordings_dir"])
        return {
            "now": now,
            "horizon_seconds": 102 * 60,
            "recordings": recordings,
            "streams": streams,
            "total_bitrate_bps": round(total_bps),
            "total_bitrate_mbit": round(total_bps / 1_000_000, 3),
            "disk": {
                "path": str(Path(self.service.config["recordings_dir"]).resolve()),
                "total": disk.total,
                "used": disk.used,
                "free": disk.free,
                "percent": round((disk.used / disk.total) * 100, 1) if disk.total else 0,
            },
        }

    def status_page_response(self):
        payload = self.recording_status_payload()
        def fmt_ts(value: int) -> str:
            return dt.datetime.fromtimestamp(value, LOCAL_TZ).strftime("%H:%M:%S")
        def fmt_bytes(value: int) -> str:
            unit = "B"
            number = float(value)
            for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
                if number < 1024 or unit == "TiB":
                    break
                number /= 1024
            return f"{number:.1f} {unit}" if unit != "B" else f"{int(number)} B"

        rec_rows = "".join(
            "<tr>"
            f"<td>{row['id']}</td>"
            f"<td>{html.escape(row['status'])}</td>"
            f"<td>{html.escape(row['channel_name'])}</td>"
            f"<td>{html.escape(row['title'])}</td>"
            f"<td>{row['frequency'] or '–'} MHz</td>"
            f"<td>{fmt_ts(row['effective_start'])}–{fmt_ts(row['effective_end'])}</td>"
            f"<td>{'läuft' if row['running_now'] else str(round(row['starts_in_seconds'] / 60)) + ' min'}</td>"
            "</tr>"
            for row in payload["recordings"]
        ) or "<tr><td colspan=7>Keine laufenden oder in den nächsten 102 Minuten startenden Aufnahmen.</td></tr>"
        stream_rows = "".join(
            "<tr>"
            f"<td>{html.escape(','.join(map(str, row['recording_ids'])))}</td>"
            f"<td>{html.escape(row['title'])}</td>"
            f"<td>{row['frequency'] or '–'} MHz</td>"
            f"<td>{html.escape(row['local_ip'])}</td>"
            f"<td>{html.escape(row['client_port'] or '–')}</td>"
            f"<td>{html.escape(row['server_port'] or '–')}</td>"
            f"<td>{row['bitrate_mbit']:.3f} Mbit/s</td>"
            f"<td>{fmt_bytes(row['segment_size'])}</td>"
            f"<td>{html.escape(Path(row['segment']).name if row['segment'] else '–')}</td>"
            "</tr>"
            for row in payload["streams"]
        ) or "<tr><td colspan=9>Keine aktiven Streams.</td></tr>"
        body = f"""<!doctype html>
<html lang="de">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>Fritz!DVR Status</title>
<style>
body{{font:15px system-ui;margin:32px auto;max-width:1200px;padding:0 18px;background:#0b0e12;color:#f3f5f7}}
a{{color:#75f0a4}} .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin:18px 0}}
.card,table{{border:1px solid #29323d;border-radius:14px;background:#12171e}} .card{{padding:14px}}
.value{{font-size:1.8rem;font-weight:850}} .muted{{color:#97a4b2}} table{{width:100%;border-collapse:collapse;overflow:hidden;margin:12px 0 28px}}
th,td{{padding:9px 10px;border-bottom:1px solid #29323d;text-align:left;vertical-align:top}} th{{color:#97a4b2;font-size:.78rem;text-transform:uppercase}} tr:last-child td{{border-bottom:0}}
.danger{{color:#ff7d7d}} code{{font-family:ui-monospace,monospace;font-size:.85em}}
</style>
<h1>Fritz!DVR Status</h1>
<p><a href="/">← Zurück</a> · {html.escape(self.service.hardware_label)} · Stand {fmt_ts(payload['now'])} · Auto-Refresh 10s · <a href="/api/dvr-status">JSON</a></p>
<div class="cards">
  <div class="card"><div class="muted">Gesamtbitrate aktiv</div><div class="value">{payload['total_bitrate_mbit']:.3f} Mbit/s</div></div>
  <div class="card"><div class="muted">Aktive Streams</div><div class="value">{len(payload['streams'])}</div></div>
  <div class="card"><div class="muted">Aufnahmen im Fenster</div><div class="value">{len(payload['recordings'])}</div><div class="muted">laufend + Start bis +102 min</div></div>
  <div class="card"><div class="muted">Platte frei</div><div class="value {'danger' if payload['disk']['free'] < 2 * 1024 ** 3 else ''}">{fmt_bytes(payload['disk']['free'])}</div><div class="muted">{payload['disk']['percent']}% belegt</div></div>
</div>
<h2>Aktive Streams / Ports / Bitrate</h2>
<table><thead><tr><th>Rec IDs</th><th>Titel</th><th>Freq</th><th>Lokale IP</th><th>Client-Port</th><th>Server-Port</th><th>Bitrate</th><th>Segment</th><th>Datei</th></tr></thead><tbody>{stream_rows}</tbody></table>
<h2>Laufende und bald startende Aufnahmen</h2>
<table><thead><tr><th>ID</th><th>Status</th><th>Sender</th><th>Titel</th><th>Freq</th><th>Effektiv</th><th>Start</th></tr></thead><tbody>{rec_rows}</tbody></table>
</html>""".encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def recording_status_value(self, recording_id: int) -> str | None:
        with self.service.database.connect() as db:
            row = db.execute("SELECT status FROM recordings WHERE id=?", (recording_id,)).fetchone()
        return row["status"] if row else None

    def latest_part(self, path: Path) -> Path | None:
        parts = [
            part for part in sorted(path.parent.glob(path.stem + ".part*" + path.suffix))
            if part.is_file() and part.stat().st_size > 100_000
        ]
        return parts[-1] if parts else None

    def part_still_growing(self, recording_id: int, part: Path, previous_size: int) -> bool:
        if self.recording_status_value(recording_id) != "recording":
            return False
        try:
            current_size = part.stat().st_size
        except OSError:
            return False
        if current_size > previous_size:
            return True
        time.sleep(0.25)
        try:
            return part.stat().st_size > current_size or self.recording_status_value(recording_id) == "recording"
        except OSError:
            return False

    def logical_stream_response(self, recording_id: int, head_only: bool = False):
        with self.service.database.connect() as db:
            row = db.execute(
                """
                SELECT r.title,r.file_path,r.status,c.url AS channel_url,c.service_id AS service_id
                FROM recordings r JOIN channels c ON c.id=r.channel_id
                WHERE r.id=?
                """,
                (recording_id,),
            ).fetchone()
        if not row or not row["file_path"]:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path = Path(row["file_path"]).resolve()
        root = Path(self.service.config["recordings_dir"]).resolve()
        if path.parent != root:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        with self.service.recorder.lock:
            active = next(
                (item for item in self.service.recorder.processes.values() if recording_id in item.recording_ids),
                None,
            )
            live_path = active.current_segment if active is not None else None
        if live_path is None and row["status"] == "recording":
            live_path = self.latest_part(path)
        if live_path is None:
            if path.is_file():
                self.serve_recording(path, head_only=head_only)
                return
            parts = sorted(path.parent.glob(path.stem + ".part*" + path.suffix))
            if parts:
                content_type = "video/mp2t" if path.suffix.lower() == ".ts" else "video/x-matroska"
                filename = safe_filename(row["title"]) + path.suffix.lower()
                self.serve_recording_sequence(parts, filename, content_type, head_only=head_only)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if self.headers.get("Range") and live_path is not None and live_path.is_file():
            # For active recordings only the bytes already present in the
            # current segment have a reliable size. Do not advertise a fake
            # final length for the live stream, but honor explicit backward
            # range requests within the current growing file.
            self.serve_recording(live_path, head_only=head_only)
            return
        if live_path is not None and live_path.suffix.lower() == ".ts":
            filename = safe_filename(row["title"]) + ".ts"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if head_only:
                return
            allowed_pids = playback_pids_from_satip_url(row["channel_url"])
            service_id = int(row["service_id"] or 0)
            pmt_pid = pmt_pid_from_satip_url(row["channel_url"])
            video_pid = primary_video_pid_from_satip_url(row["channel_url"])
            part_index = 0
            try:
                while True:
                    parts = [
                        part for part in sorted(path.parent.glob(path.stem + ".part*.ts"))
                        if part.stat().st_size > 100_000
                    ]
                    if part_index < len(parts):
                        part = parts[part_index]
                        with part.open("rb") as source:
                            pat_seen = not allowed_pids
                            media_started = video_pid is None
                            pat_counter = 0
                            while True:
                                chunk = source.read(188 * 1024)
                                if chunk:
                                    if allowed_pids:
                                        filtered = bytearray()
                                        packet_count = len(chunk) // 188
                                        for index in range(packet_count):
                                            packet = chunk[index * 188 : (index + 1) * 188]
                                            if len(packet) != 188 or packet[0] != 0x47:
                                                continue
                                            pid = ((packet[1] & 0x1F) << 8) | packet[2]
                                            if pid == 0 and service_id and pmt_pid is not None:
                                                filtered.extend(pat_packet(service_id, pmt_pid, pat_counter))
                                                pat_counter = (pat_counter + 1) & 0x0F
                                                pat_seen = True
                                                continue
                                            if not pat_seen:
                                                if pid == 0 and packet[1] & 0x40:
                                                    pat_seen = True
                                                else:
                                                    continue
                                            if not media_started:
                                                if pid == video_pid and payload_has_h264_sps(packet):
                                                    media_started = True
                                                elif pid != pmt_pid:
                                                    continue
                                            if pid in allowed_pids:
                                                filtered.extend(packet)
                                        if filtered:
                                            self.wfile.write(filtered)
                                            self.wfile.flush()
                                    else:
                                        self.wfile.write(chunk)
                                        self.wfile.flush()
                                    continue
                                previous_size = source.tell()
                                with self.service.recorder.lock:
                                    current = next(
                                        (
                                            item for item in self.service.recorder.processes.values()
                                            if recording_id in item.recording_ids
                                        ),
                                        None,
                                    )
                                    still_growing = (
                                        current is not None
                                        and current.current_segment == part
                                        and current.process is not None
                                        and current.process.poll() is None
                                    )
                                if not still_growing:
                                    still_growing = self.part_still_growing(recording_id, part, previous_size)
                                if still_growing:
                                    time.sleep(0.25)
                                    continue
                                break
                        part_index += 1
                        continue
                    with self.service.recorder.lock:
                        current = next(
                            (
                                item for item in self.service.recorder.processes.values()
                                if recording_id in item.recording_ids
                            ),
                            None,
                        )
                    if current is None and self.recording_status_value(recording_id) != "recording":
                        break
                    time.sleep(0.25)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if live_path is not None and live_path.is_file():
            parts = [
                part for part in sorted(path.parent.glob(path.stem + ".part*.mkv"))
                if part.stat().st_size > 100_000
            ]
            if len(parts) > 1:
                handle = tempfile.NamedTemporaryFile(
                    mode="w", prefix=f"recording-{recording_id}-", suffix=".concat", delete=False
                )
                with handle:
                    handle.write("".join(f"file '{part}'\n" for part in parts))
                concat_path = Path(handle.name)
                filename = safe_filename(row["title"]) + ".mkv"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Content-Disposition", f'inline; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if head_only:
                    concat_path.unlink(missing_ok=True)
                    return
                command = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_path),
                    "-map", "0", "-c", "copy", "-map_metadata", "-1", "-f", "matroska", "pipe:1",
                ]
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    while True:
                        chunk = process.stdout.read(1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    process.terminate()
                finally:
                    if process.stdout:
                        process.stdout.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    concat_path.unlink(missing_ok=True)
                return
            filename = safe_filename(row["title"]) + ".mkv"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if head_only:
                return
            try:
                with live_path.open("rb") as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if chunk:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            continue
                        previous_size = source.tell()
                        with self.service.recorder.lock:
                            current = next(
                                (
                                    item for item in self.service.recorder.processes.values()
                                    if recording_id in item.recording_ids
                                ),
                                None,
                            )
                            still_growing = (
                                current is not None
                                and current.current_segment == live_path
                                and current.process is not None
                                and current.process.poll() is None
                            )
                        if not still_growing:
                            still_growing = self.part_still_growing(recording_id, live_path, previous_size)
                        if not still_growing:
                            break
                        time.sleep(0.25)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if path.is_file():
            if path.suffix.lower() == ".ts":
                self.filtered_ts_response(
                    path, row["title"], playback_pids_from_satip_url(row["channel_url"]),
                    int(row["service_id"] or 0), pmt_pid_from_satip_url(row["channel_url"]),
                    primary_video_pid_from_satip_url(row["channel_url"]),
                    head_only=head_only,
                )
            else:
                self.serve_recording(path, head_only=head_only)
            return
        parts = sorted(path.parent.glob(path.stem + ".part*" + path.suffix))
        if parts:
            if path.suffix.lower() == ".ts":
                self.filtered_ts_response(
                    parts[-1], row["title"], playback_pids_from_satip_url(row["channel_url"]),
                    int(row["service_id"] or 0), pmt_pid_from_satip_url(row["channel_url"]),
                    primary_video_pid_from_satip_url(row["channel_url"]),
                    head_only=head_only,
                )
            else:
                self.serve_recording(parts[-1], head_only=head_only)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def filtered_ts_response(
        self, path: Path, title: str, allowed_pids: set[int],
        service_id: int = 0, pmt_pid: int | None = None, video_pid: int | None = None,
        head_only: bool = False,
    ):
        filename = safe_filename(title) + ".ts"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return
        try:
            with path.open("rb") as source:
                pat_seen = not allowed_pids
                media_started = video_pid is None
                pat_counter = 0
                while True:
                    chunk = source.read(188 * 1024)
                    if not chunk:
                        break
                    if not allowed_pids:
                        self.wfile.write(chunk)
                        continue
                    filtered = bytearray()
                    packet_count = len(chunk) // 188
                    for index in range(packet_count):
                        packet = chunk[index * 188 : (index + 1) * 188]
                        if len(packet) != 188 or packet[0] != 0x47:
                            continue
                        pid = ((packet[1] & 0x1F) << 8) | packet[2]
                        if pid == 0 and service_id and pmt_pid is not None:
                            filtered.extend(pat_packet(service_id, pmt_pid, pat_counter))
                            pat_counter = (pat_counter + 1) & 0x0F
                            pat_seen = True
                            continue
                        if not pat_seen:
                            if pid == 0 and packet[1] & 0x40:
                                pat_seen = True
                            else:
                                continue
                        if not media_started:
                            if pid == video_pid and payload_has_h264_sps(packet):
                                media_started = True
                            elif pid != pmt_pid:
                                continue
                        if pid in allowed_pids:
                            filtered.extend(packet)
                    if filtered:
                        self.wfile.write(filtered)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        playlist_match = re.fullmatch(r"/api/recordings/(\d+)/playlist\.m3u", parsed.path)
        if playlist_match:
            self.playlist_response(int(playlist_match.group(1)))
            return
        mobile_playlist_match = re.fullmatch(r"/api/recordings/(\d+)/mobile\.m3u", parsed.path)
        if mobile_playlist_match:
            self.mobile_playlist_response(int(mobile_playlist_match.group(1)))
            return
        mobile_stream_match = re.fullmatch(r"/api/recordings/(\d+)/mobile\.mp4", parsed.path)
        if mobile_stream_match:
            self.mobile_stream_response(int(mobile_stream_match.group(1)))
            return
        logical_stream_match = re.fullmatch(r"/api/recordings/(\d+)/stream\.(?:mkv|ts)", parsed.path)
        if logical_stream_match:
            self.logical_stream_response(int(logical_stream_match.group(1)))
            return
        if parsed.path in ("/recordings", "/recordings/"):
            self.recordings_index()
            return
        if parsed.path.startswith("/recordings/"):
            path = self.recording_path(parsed.path)
            if not path:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.serve_recording(path)
            return
        if parsed.path == "/status":
            self.status_page_response()
            return
        if parsed.path == "/api/dvr-status":
            self.json_response(self.recording_status_payload())
            return
        if parsed.path == "/api/status":
            with self.service.database.connect() as db:
                counts = {
                    "channels": db.execute("SELECT COUNT(*) FROM channels WHERE active=1 AND blacklisted=0 AND service_id IS NOT NULL").fetchone()[0],
                    "blacklisted_channels": db.execute("SELECT COUNT(*) FROM channels WHERE active=1 AND blacklisted=1").fetchone()[0],
                    "events": db.execute("SELECT COUNT(*) FROM events WHERE end_ts>?", (int(time.time()),)).fetchone()[0],
                    "recordings": db.execute("SELECT COUNT(*) FROM recordings").fetchone()[0],
                    "rules": db.execute("SELECT COUNT(*) FROM recording_rules WHERE enabled=1").fetchone()[0],
                }
            counts["conflicts"] = len(find_recording_conflicts(self.service.database, self.service.recorder.max_parallel_recordings()))
            disk = shutil.disk_usage(self.service.config["recordings_dir"])
            self.json_response({
                "metadata": self.service.database.get_meta(),
                "hardware": {
                    "label": self.service.hardware_label,
                    "fritzbox_url": self.service.config["fritzbox_url"],
                },
                "counts": counts,
                "disk": {
                    "path": str(Path(self.service.config["recordings_dir"]).resolve()),
                    "total": disk.total,
                    "used": disk.used,
                    "free": disk.free,
                    "percent": round((disk.used / disk.total) * 100, 1) if disk.total else 0,
                },
                "source_ips": self.service.source_pool.snapshot(),
            })
            return
        if parsed.path == "/api/events":
            query = parse_qs(parsed.query)
            date_text = query.get("date", [dt.datetime.now(LOCAL_TZ).date().isoformat()])[0]
            try:
                day = dt.date.fromisoformat(date_text)
            except ValueError:
                self.json_response({"error": "Ungültiges Datum"}, HTTPStatus.BAD_REQUEST)
                return
            start = int(dt.datetime.combine(day, dt.time.min, LOCAL_TZ).timestamp())
            end = int((dt.datetime.combine(day, dt.time.min, LOCAL_TZ) + dt.timedelta(days=1)).timestamp())
            search = query.get("q", [""])[0].strip()
            params: list
            where_sql: str
            if search:
                needle = f"%{search}%"
                where_sql = "e.end_ts>? AND (e.title LIKE ? OR e.subtitle LIKE ? OR e.description LIKE ? OR c.name LIKE ?)"
                params = [int(time.time()), needle, needle, needle, needle]
                order_sql = "e.start_ts,c.name"
            else:
                where_sql = "e.start_ts<? AND e.end_ts>?"
                params = [end, start]
                order_sql = "c.name,e.start_ts"
            with self.service.database.connect() as db:
                rows = db.execute(
                    """
                    SELECT e.*,c.id AS channel_id,c.name AS channel_name,
                           EXISTS(SELECT 1 FROM recordings r WHERE r.event_row_id=e.id AND r.status NOT IN ('cancelled')) AS scheduled,
                           EXISTS(SELECT 1 FROM recording_rules rr WHERE rr.channel_id=c.id AND rr.title=e.title COLLATE NOCASE AND rr.enabled=1) AS auto_rule
                    FROM events e JOIN channels c ON c.service_id=e.service_id AND c.active=1 AND c.blacklisted=0
                    WHERE """ + where_sql + " ORDER BY " + order_sql,
                    params,
                ).fetchall()
            self.json_response({"date": date_text, "global_search": bool(search), "events": [dict(row) for row in rows]})
            return
        if parsed.path == "/api/recordings":
            with self.service.database.connect() as db:
                rows = db.execute(
                    "SELECT r.*,c.name AS channel_name FROM recordings r JOIN channels c ON c.id=r.channel_id ORDER BY r.start_ts DESC"
                ).fetchall()
            self.json_response({"recordings": [dict(row) for row in rows]})
            return
        if parsed.path == "/api/rules":
            with self.service.database.connect() as db:
                rows = db.execute(
                    """
                    SELECT rr.*,c.name AS channel_name,
                           (SELECT COUNT(*) FROM recordings r JOIN events e ON e.id=r.event_row_id
                            WHERE r.channel_id=rr.channel_id AND e.title=rr.title COLLATE NOCASE AND r.status!='cancelled') AS recording_count
                    FROM recording_rules rr JOIN channels c ON c.id=rr.channel_id
                    WHERE rr.enabled=1 ORDER BY rr.title,c.name
                    """
                ).fetchall()
            self.json_response({"rules": [dict(row) for row in rows]})
            return
        if parsed.path == "/api/conflicts":
            tuner_count = self.service.recorder.max_parallel_recordings()
            conflicts = find_recording_conflicts(self.service.database, tuner_count)
            self.json_response({"tuner_count": tuner_count, "conflicts": conflicts})
            return
        if parsed.path == "/api/channels":
            with self.service.database.connect() as db:
                rows = db.execute(
                    """
                    SELECT c.id,c.name,c.frequency,c.blacklisted,c.service_id,
                           EXISTS(SELECT 1 FROM events e WHERE e.service_id=c.service_id AND e.end_ts>?) AS has_epg
                    FROM channels c WHERE c.active=1 ORDER BY c.blacklisted,c.name COLLATE NOCASE
                    """,
                    (int(time.time()),),
                ).fetchall()
            self.json_response({"channels": [dict(row) for row in rows]})
            return
        super().do_GET()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        mobile_stream_match = re.fullmatch(r"/api/recordings/(\d+)/mobile\.mp4", parsed.path)
        if mobile_stream_match:
            self.mobile_stream_response(int(mobile_stream_match.group(1)), head_only=True)
            return
        logical_stream_match = re.fullmatch(r"/api/recordings/(\d+)/stream\.(?:mkv|ts)", parsed.path)
        if logical_stream_match:
            self.logical_stream_response(int(logical_stream_match.group(1)), head_only=True)
            return
        if parsed.path.startswith("/recordings/"):
            path = self.recording_path(parsed.path)
            if not path:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.serve_recording(path, head_only=True)
            return
        super().do_HEAD()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/recordings/manual":
            payload = self.read_json()
            try:
                channel_id = int(payload.get("channel_id", 0))
                title = str(payload.get("title", "")).strip()
                start_dt = dt.datetime.fromisoformat(str(payload.get("start", "")))
                end_dt = dt.datetime.fromisoformat(str(payload.get("end", "")))
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=LOCAL_TZ)
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=LOCAL_TZ)
                start_ts, end_ts = int(start_dt.timestamp()), int(end_dt.timestamp())
                padding_before = int(payload.get("padding_before", self.service.config["padding_before_minutes"])) * 60
                padding_after = int(payload.get("padding_after", self.service.config["padding_after_minutes"])) * 60
            except (TypeError, ValueError):
                self.json_response({"error": "Ungültige Angaben für die manuelle Aufnahme"}, HTTPStatus.BAD_REQUEST)
                return
            now = int(time.time())
            if not title:
                self.json_response({"error": "Bitte einen Titel angeben"}, HTTPStatus.BAD_REQUEST)
                return
            if end_ts <= start_ts or end_ts <= now:
                self.json_response({"error": "Das Ende muss nach dem Start und in der Zukunft liegen"}, HTTPStatus.BAD_REQUEST)
                return
            if end_ts - start_ts > 24 * 3600:
                self.json_response({"error": "Eine manuelle Aufnahme darf höchstens 24 Stunden dauern"}, HTTPStatus.BAD_REQUEST)
                return
            if not 0 <= padding_before <= 3600 or not 0 <= padding_after <= 7200:
                self.json_response({"error": "Ungültiger Vor- oder Nachlauf"}, HTTPStatus.BAD_REQUEST)
                return
            with self.service.database.connect() as db:
                channel = db.execute(
                    "SELECT id,name FROM channels WHERE id=? AND active=1 AND blacklisted=0",
                    (channel_id,),
                ).fetchone()
                if not channel:
                    self.json_response({"error": "Sender nicht gefunden oder ausgeblendet"}, HTTPStatus.NOT_FOUND)
                    return
                cursor = db.execute(
                    """
                    INSERT INTO recordings(
                      event_row_id,channel_id,title,start_ts,end_ts,padding_before,padding_after,status,created_at,updated_at
                    ) VALUES(NULL,?,?,?,?,?,?,'scheduled',?,?)
                    """,
                    (channel_id, title, start_ts, end_ts, padding_before, padding_after, now, now),
                )
            self.json_response(
                {"id": cursor.lastrowid, "status": "scheduled", "channel": channel["name"]},
                HTTPStatus.CREATED,
            )
            return
        restart_match = re.fullmatch(r"/api/recordings/(\d+)/restart", parsed.path)
        if restart_match:
            new_id = self.service.recorder.restart(int(restart_match.group(1)))
            if new_id is None:
                self.json_response({"error": "Laufende Aufnahme nicht gefunden oder bereits beendet"}, HTTPStatus.CONFLICT)
                return
            self.json_response({"id": new_id, "status": "scheduled"}, HTTPStatus.CREATED)
            return
        if parsed.path == "/api/import":
            if not self.service.worker_enabled:
                requested_at = int(time.time())
                self.service.database.set_meta("manual_import_requested_at", requested_at)
                self.json_response({"status": "queued", "requested_at": requested_at}, HTTPStatus.ACCEPTED)
                return
            if self.service.importer.lock.locked():
                self.json_response({"status": "busy"}, HTTPStatus.CONFLICT)
                return
            threading.Thread(target=self._manual_import, daemon=True).start()
            self.json_response({"status": "started"}, HTTPStatus.ACCEPTED)
            return
        if parsed.path == "/api/recordings":
            payload = self.read_json()
            event_row_id = int(payload.get("event_id", 0))
            with self.service.database.connect() as db:
                event = db.execute(
                    "SELECT e.*,c.id AS channel_id FROM events e JOIN channels c ON c.service_id=e.service_id WHERE e.id=?",
                    (event_row_id,),
                ).fetchone()
                if not event:
                    self.json_response({"error": "Sendung nicht gefunden"}, HTTPStatus.NOT_FOUND)
                    return
                existing = db.execute(
                    "SELECT id FROM recordings WHERE event_row_id=? AND status NOT IN ('cancelled','failed','missed')",
                    (event_row_id,),
                ).fetchone()
                if existing:
                    self.json_response({"error": "Aufnahme ist bereits programmiert"}, HTTPStatus.CONFLICT)
                    return
                now = int(time.time())
                cursor = db.execute(
                    """
                    INSERT INTO recordings(event_row_id,channel_id,title,start_ts,end_ts,padding_before,padding_after,status,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event_row_id, event["channel_id"], event["title"], event["start_ts"], event["end_ts"],
                        int(payload.get("padding_before", self.service.config["padding_before_minutes"])) * 60,
                        int(payload.get("padding_after", self.service.config["padding_after_minutes"])) * 60,
                        "scheduled", now, now,
                    ),
                )
            self.json_response({"id": cursor.lastrowid, "status": "scheduled"}, HTTPStatus.CREATED)
            return
        if parsed.path == "/api/rules":
            payload = self.read_json()
            event_row_id = int(payload.get("event_id", 0))
            with self.service.database.connect() as db:
                event = db.execute(
                    "SELECT e.title,c.id AS channel_id,c.name AS channel_name FROM events e JOIN channels c ON c.service_id=e.service_id WHERE e.id=?",
                    (event_row_id,),
                ).fetchone()
                if not event:
                    self.json_response({"error": "Sendung nicht gefunden"}, HTTPStatus.NOT_FOUND)
                    return
                now = int(time.time())
                try:
                    cursor = db.execute(
                        "INSERT INTO recording_rules(channel_id,title,enabled,created_at) VALUES(?,?,1,?)",
                        (event["channel_id"], event["title"], now),
                    )
                except sqlite3.IntegrityError:
                    self.json_response({"error": "Auto-Aufnahme existiert bereits"}, HTTPStatus.CONFLICT)
                    return
            scheduled = apply_recording_rules(self.service.database, self.service.config)
            self.json_response(
                {"id": cursor.lastrowid, "title": event["title"], "channel": event["channel_name"], "scheduled": scheduled},
                HTTPStatus.CREATED,
            )
            return
        if parsed.path == "/api/channels/blacklist-presets":
            payload = self.read_json()
            preset = payload.get("preset")
            with self.service.database.connect() as db:
                if preset == "shopping_religion":
                    prefixes = (
                        "QVC%", "HSE", "HSE %", "1-2-3.tv%", "Channel21%", "Channel 21%", "sonnenklar%",
                        "Shop LC%", "Juwelo%", "Bibel TV%", "K-TV%", "Hope TV%", "SonLife%",
                        "Spirit TV%", "DIE NEUE ZEIT TV%",
                    )
                    where = " OR ".join("name LIKE ?" for _ in prefixes)
                    cursor = db.execute(f"UPDATE channels SET blacklisted=1 WHERE active=1 AND ({where})", prefixes)
                elif preset == "sd_duplicates":
                    channels = [dict(row) for row in db.execute("SELECT id,name FROM channels WHERE active=1")]
                    hd_bases = {
                        re.sub(r"(?:hd|sd)$", "", normalize_name(row["name"]))
                        for row in channels if re.search(r"(?:^|\s)HD(?:\s|$)", row["name"], re.IGNORECASE)
                    }
                    ids = [
                        row["id"] for row in channels
                        if not re.search(r"(?:^|\s)HD(?:\s|$)", row["name"], re.IGNORECASE)
                        and re.sub(r"(?:hd|sd)$", "", normalize_name(row["name"])) in hd_bases
                    ]
                    cursor = db.execute(
                        f"UPDATE channels SET blacklisted=1 WHERE id IN ({','.join('?' for _ in ids)})", ids
                    ) if ids else None
                elif preset == "clear":
                    cursor = db.execute("UPDATE channels SET blacklisted=0 WHERE active=1")
                else:
                    self.json_response({"error": "Unbekannte Blacklist-Aktion"}, HTTPStatus.BAD_REQUEST)
                    return
            self.json_response({"status": "updated", "changed": cursor.rowcount if cursor else 0})
            return
        self.json_response({"error": "Nicht gefunden"}, HTTPStatus.NOT_FOUND)

    def _manual_import(self):
        try:
            self.service.importer.run()
        except Exception as error:
            print(f"Manual EPG import failed: {error}", flush=True)

    def do_PATCH(self):
        channel_match = re.fullmatch(r"/api/channels/(\d+)", urlparse(self.path).path)
        if channel_match:
            payload = self.read_json()
            blacklisted = 1 if payload.get("blacklisted") else 0
            with self.service.database.connect() as db:
                cursor = db.execute(
                    "UPDATE channels SET blacklisted=? WHERE id=? AND active=1",
                    (blacklisted, int(channel_match.group(1))),
                )
            if not cursor.rowcount:
                self.json_response({"error": "Sender nicht gefunden"}, HTTPStatus.NOT_FOUND)
                return
            self.json_response({"status": "updated", "blacklisted": blacklisted})
            return
        match = re.fullmatch(r"/api/recordings/(\d+)", urlparse(self.path).path)
        if not match:
            self.json_response({"error": "Nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        payload = self.read_json()
        updates = []
        values = []
        if "priority" in payload:
            priority = int(payload["priority"])
            if priority not in (-100, 0, 100):
                self.json_response({"error": "Ungültige Priorität"}, HTTPStatus.BAD_REQUEST)
                return
            updates.append("priority=?")
            values.append(priority)
        for field in ("padding_before", "padding_after"):
            if field in payload:
                minutes = int(payload[field])
                maximum = 60 if field == "padding_before" else 120
                if not 0 <= minutes <= maximum:
                    self.json_response({"error": "Ungültiger Vor-/Nachlauf"}, HTTPStatus.BAD_REQUEST)
                    return
                updates.append(f"{field}=?")
                values.append(minutes * 60)
        if not updates:
            self.json_response({"error": "Keine Änderung angegeben"}, HTTPStatus.BAD_REQUEST)
            return
        values.extend([int(time.time()), int(match.group(1))])
        with self.service.database.connect() as db:
            cursor = db.execute(
                f"UPDATE recordings SET {','.join(updates)},updated_at=? WHERE id=? AND status IN ('scheduled','interrupted')",
                values,
            )
        if not cursor.rowcount:
            self.json_response({"error": "Aufnahme ist nicht mehr änderbar"}, HTTPStatus.CONFLICT)
            return
        self.json_response({"status": "updated"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        rule_match = re.fullmatch(r"/api/rules/(\d+)", path)
        if rule_match:
            with self.service.database.connect() as db:
                cursor = db.execute("DELETE FROM recording_rules WHERE id=?", (int(rule_match.group(1)),))
            if cursor.rowcount:
                self.json_response({"status": "deleted"})
            else:
                self.json_response({"error": "Regel nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        match = re.fullmatch(r"/api/recordings/(\d+)", path)
        if not match:
            self.json_response({"error": "Nicht gefunden"}, HTTPStatus.NOT_FOUND)
            return
        recording_id = int(match.group(1))
        with self.service.recorder.lock:
            active = self.service.recorder.processes.get(recording_id)
            if active and active.process is not None and active.process.poll() is None:
                active.process.send_signal(signal.SIGINT)
            with self.service.database.connect() as db:
                cursor = db.execute(
                    "UPDATE recordings SET status='cancelled',updated_at=? WHERE id=? AND status IN ('scheduled','interrupted')",
                    (int(time.time()), recording_id),
                )
        if cursor.rowcount:
            self.json_response({"status": "cancelled"})
        else:
            self.json_response({"error": "Laufende oder beendete Aufnahme kann hier nicht gelöscht werden"}, HTTPStatus.CONFLICT)


def main():
    parser = argparse.ArgumentParser(description="FRITZ!Box EPG and DVR")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--import-once", action="store_true")
    parser.add_argument("--role", choices=("all", "worker", "web"), default="all")
    args = parser.parse_args()
    config = load_config(args.config.resolve())
    service = Service(config, worker_enabled=args.role in ("all", "worker"))
    if args.import_once:
        print(json.dumps(service.importer.run(), ensure_ascii=False, indent=2))
        return
    if args.role == "worker":
        def stop_signal(_signum, _frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop_signal)
        print("Fritz!DVR Worker läuft (Recorder + EPG)", flush=True)
        try:
            service.background()
        except KeyboardInterrupt:
            pass
        finally:
            service.shutdown()
        return
    ApiHandler.service = service
    background = None
    if args.role == "all":
        background = threading.Thread(target=service.background, name="epg-scheduler", daemon=True)
        background.start()
    server = ThreadingHTTPServer((config["bind"], int(config["port"])), ApiHandler)
    def stop_signal(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop_signal)
    print(f"Fritz!DVR Web läuft auf http://{config['bind']}:{config['port']} (role={args.role})", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.shutdown()


if __name__ == "__main__":
    main()
