#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


VIDEO_STREAM_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0x80, 0xEA}
AUDIO_STREAM_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86}
TS_CLOCK = 90_000


@dataclass
class StreamStats:
    pid: int
    stream_type: int | None = None
    kind: str = "unknown"
    pts: list[float] = field(default_factory=list)
    dts: list[float] = field(default_factory=list)
    pcr: list[float] = field(default_factory=list)
    pes_packets: int = 0
    cc_errors: int = 0
    tei_errors: int = 0
    payload_packets: int = 0
    packets: int = 0

    def duration(self) -> float:
        values = self.pts or self.pcr
        if len(values) < 2:
            return 0.0
        return max(0.0, values[-1] - values[0])


def pct(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    index = (len(values) - 1) * percentile
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return values[int(index)]
    return values[lower] + (values[upper] - values[lower]) * (index - lower)


def human_seconds(value: float) -> str:
    if value <= 0:
        return "0.000s"
    if value < 120:
        return f"{value:.3f}s"
    minutes, seconds = divmod(value, 60)
    return f"{int(minutes)}m {seconds:.1f}s"


def determine_ts_layout(path: Path) -> tuple[int, int, float]:
    with path.open("rb") as handle:
        sample = handle.read(1024 * 1024)
    best = (188, 0, -1.0)
    for packet_size in (188, 204):
        for offset in range(packet_size):
            positions = range(offset, len(sample), packet_size)
            total = 0
            good = 0
            for pos in positions:
                if pos >= len(sample):
                    break
                total += 1
                if sample[pos] == 0x47:
                    good += 1
            if total >= 10:
                ratio = good / total
                if ratio > best[2]:
                    best = (packet_size, offset, ratio)
    return best


def parse_timestamp(data: bytes) -> int:
    return (
        ((data[0] >> 1) & 0x07) << 30
        | data[1] << 22
        | ((data[2] >> 1) & 0x7F) << 15
        | data[3] << 7
        | ((data[4] >> 1) & 0x7F)
    )


def unwrap_ts33(value: int, last_raw: int | None, offset: int) -> tuple[int, int]:
    if last_raw is None:
        return value, 0
    wrap = 1 << 33
    if value < last_raw and last_raw - value > wrap // 2:
        offset += wrap
    elif value > last_raw and value - last_raw > wrap // 2:
        offset -= wrap
    return value + offset, offset


def parse_pat(payload: bytes) -> dict[int, int]:
    if len(payload) < 8 or payload[0] != 0x00:
        return {}
    section_length = ((payload[1] & 0x0F) << 8) | payload[2]
    end = min(len(payload), 3 + section_length - 4)
    result: dict[int, int] = {}
    pos = 8
    while pos + 4 <= end:
        program = (payload[pos] << 8) | payload[pos + 1]
        pid = ((payload[pos + 2] & 0x1F) << 8) | payload[pos + 3]
        if program:
            result[program] = pid
        pos += 4
    return result


def parse_pmt(payload: bytes) -> tuple[int | None, dict[int, int]]:
    if len(payload) < 12 or payload[0] != 0x02:
        return None, {}
    section_length = ((payload[1] & 0x0F) << 8) | payload[2]
    section_end = min(len(payload), 3 + section_length - 4)
    pcr_pid = ((payload[8] & 0x1F) << 8) | payload[9]
    program_info_length = ((payload[10] & 0x0F) << 8) | payload[11]
    pos = 12 + program_info_length
    streams: dict[int, int] = {}
    while pos + 5 <= section_end:
        stream_type = payload[pos]
        elementary_pid = ((payload[pos + 1] & 0x1F) << 8) | payload[pos + 2]
        es_info_length = ((payload[pos + 3] & 0x0F) << 8) | payload[pos + 4]
        streams[elementary_pid] = stream_type
        pos += 5 + es_info_length
    return pcr_pid, streams


def psi_payload(packet_payload: bytes, pusi: bool) -> bytes:
    if not pusi or not packet_payload:
        return b""
    pointer = packet_payload[0]
    start = 1 + pointer
    if start >= len(packet_payload):
        return b""
    return packet_payload[start:]


def parse_pes_timestamps(payload: bytes) -> tuple[int | None, int | None]:
    if len(payload) < 14 or payload[0:3] != b"\x00\x00\x01":
        return None, None
    stream_id = payload[3]
    if stream_id in {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF}:
        return None, None
    flags = (payload[7] >> 6) & 0x03
    header_len = payload[8]
    if len(payload) < 9 + header_len:
        return None, None
    pts = dts = None
    if flags in (0x02, 0x03) and len(payload) >= 14:
        pts = parse_timestamp(payload[9:14])
    if flags == 0x03 and len(payload) >= 19:
        dts = parse_timestamp(payload[14:19])
    return pts, dts


def pcr_value(adaptation: bytes) -> int | None:
    if len(adaptation) < 7:
        return None
    flags = adaptation[1]
    if not flags & 0x10:
        return None
    raw = adaptation[2:8]
    base = (
        raw[0] << 25
        | raw[1] << 17
        | raw[2] << 9
        | raw[3] << 1
        | raw[4] >> 7
    )
    return base


def stream_kind(stream_type: int | None) -> str:
    if stream_type in VIDEO_STREAM_TYPES:
        return "video"
    if stream_type in AUDIO_STREAM_TYPES:
        return "audio"
    return "unknown"


def timeline_anomalies(values: list[float], kind: str) -> dict:
    if len(values) < 2:
        return {"count": 0, "backward": 0, "large_gaps": 0, "max_gap": 0.0, "p95_delta": 0.0, "median_delta": 0.0}
    deltas = [b - a for a, b in zip(values, values[1:])]
    positive = [d for d in deltas if d >= 0]
    threshold = 1.0 if kind == "video" else 0.5 if kind == "audio" else 1.0
    return {
        "count": len(deltas),
        "backward": sum(1 for d in deltas if d < -0.2),
        "large_gaps": sum(1 for d in deltas if d > threshold),
        "max_gap": max(positive) if positive else 0.0,
        "p95_delta": pct(positive, 0.95) if positive else 0.0,
        "median_delta": statistics.median(positive) if positive else 0.0,
    }


def av_offsets(video_pts: list[float], audio_pts: list[float]) -> dict:
    if not video_pts or not audio_pts:
        return {"samples": 0, "median_abs": 0.0, "p95_abs": 0.0, "max_abs": 0.0}
    offsets: list[float] = []
    j = 0
    audio = audio_pts
    step = max(1, len(video_pts) // 20_000)
    for v in video_pts[::step]:
        while j + 1 < len(audio) and abs(audio[j + 1] - v) <= abs(audio[j] - v):
            j += 1
        offsets.append(abs(audio[j] - v))
    return {
        "samples": len(offsets),
        "median_abs": statistics.median(offsets) if offsets else 0.0,
        "p95_abs": pct(offsets, 0.95),
        "max_abs": max(offsets) if offsets else 0.0,
    }


def select_primary_av_pair(
    stats: dict[int, StreamStats], program_streams: dict[int, dict[int, int]]
) -> tuple[StreamStats | None, StreamStats | None, dict]:
    candidates: list[tuple[float, StreamStats, StreamStats, dict]] = []
    for streams in program_streams.values():
        videos = [stats[pid] for pid, stype in streams.items() if stype in VIDEO_STREAM_TYPES and stats[pid].pts]
        audios = [stats[pid] for pid, stype in streams.items() if stype in AUDIO_STREAM_TYPES and stats[pid].pts]
        for video in videos:
            for audio in audios:
                av = av_offsets(video.pts, audio.pts)
                # Prefer long, plausible same-program pairs. The plausibility
                # term avoids selecting unrelated elementary streams in raw
                # multiplex files where multiple services are present.
                score = len(video.pts) + len(audio.pts) - min(av["p95_abs"], 60.0) * 1000
                candidates.append((score, video, audio, av))
    if candidates:
        _, video, audio, av = max(candidates, key=lambda item: item[0])
        return video, audio, av

    videos = sorted(
        (st for st in stats.values() if st.kind == "video" and st.pts),
        key=lambda s: len(s.pts),
        reverse=True,
    )
    audios = sorted(
        (st for st in stats.values() if st.kind == "audio" and st.pts),
        key=lambda s: len(s.pts),
        reverse=True,
    )
    video = videos[0] if videos else None
    audio = audios[0] if audios else None
    return video, audio, av_offsets(video.pts if video else [], audio.pts if audio else [])


def analyze_ts(path: Path) -> dict:
    packet_size, offset, sync_ratio = determine_ts_layout(path)
    stats: dict[int, StreamStats] = defaultdict(lambda: StreamStats(pid=-1))
    last_cc: dict[int, int] = {}
    pmt_pids: set[int] = set()
    programs: dict[int, int] = {}
    pmt_to_program: dict[int, int] = {}
    program_streams: dict[int, dict[int, int]] = {}
    streams: dict[int, int] = {}
    last_pts_raw: dict[int, int] = {}
    pts_offsets: dict[int, int] = defaultdict(int)
    last_dts_raw: dict[int, int] = {}
    dts_offsets: dict[int, int] = defaultdict(int)
    last_pcr_raw: dict[int, int] = {}
    pcr_offsets: dict[int, int] = defaultdict(int)
    packet_count = 0
    sync_errors = 0
    total_payload_packets = 0

    with path.open("rb") as handle:
        if offset:
            handle.read(offset)
        while True:
            packet = handle.read(packet_size)
            if not packet:
                break
            if len(packet) < packet_size:
                sync_errors += 1
                break
            packet = packet[:188]
            packet_count += 1
            if packet[0] != 0x47:
                sync_errors += 1
                continue

            tei = bool(packet[1] & 0x80)
            pusi = bool(packet[1] & 0x40)
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            afc = (packet[3] >> 4) & 0x03
            cc = packet[3] & 0x0F
            has_adaptation = afc in (2, 3)
            has_payload = afc in (1, 3)
            payload_start = 4
            discontinuity = False
            st = stats[pid]
            st.pid = pid
            st.packets += 1
            if tei:
                st.tei_errors += 1
            if has_adaptation:
                length = packet[4]
                adaptation = packet[4 : 5 + length]
                if len(adaptation) > 1:
                    discontinuity = bool(adaptation[1] & 0x80)
                pcr = pcr_value(adaptation)
                if pcr is not None:
                    unwrapped, pcr_offsets[pid] = unwrap_ts33(pcr, last_pcr_raw.get(pid), pcr_offsets[pid])
                    last_pcr_raw[pid] = pcr
                    st.pcr.append(unwrapped / TS_CLOCK)
                payload_start = 5 + length
            if has_payload:
                total_payload_packets += 1
                st.payload_packets += 1
                expected = ((last_cc[pid] + 1) & 0x0F) if pid in last_cc else cc
                if pid in last_cc and cc != expected and not discontinuity:
                    st.cc_errors += 1
                last_cc[pid] = cc
            if not has_payload or payload_start >= 188:
                continue
            payload = packet[payload_start:]

            if pid == 0:
                new_programs = parse_pat(psi_payload(payload, pusi))
                if new_programs:
                    programs.update(new_programs)
                    pmt_pids.update(new_programs.values())
                    pmt_to_program.update({pmt_pid: program for program, pmt_pid in new_programs.items()})
            elif pid in pmt_pids:
                _pcr_pid, new_streams = parse_pmt(psi_payload(payload, pusi))
                if new_streams:
                    streams.update(new_streams)
                    if pid in pmt_to_program:
                        program_streams[pmt_to_program[pid]] = dict(new_streams)
                    for spid, stype in new_streams.items():
                        stats[spid].pid = spid
                        stats[spid].stream_type = stype
                        stats[spid].kind = stream_kind(stype)

            if pusi:
                pts, dts = parse_pes_timestamps(payload)
                if pts is not None:
                    unwrapped, pts_offsets[pid] = unwrap_ts33(pts, last_pts_raw.get(pid), pts_offsets[pid])
                    last_pts_raw[pid] = pts
                    stats[pid].pts.append(unwrapped / TS_CLOCK)
                    stats[pid].pes_packets += 1
                if dts is not None:
                    unwrapped, dts_offsets[pid] = unwrap_ts33(dts, last_dts_raw.get(pid), dts_offsets[pid])
                    last_dts_raw[pid] = dts
                    stats[pid].dts.append(unwrapped / TS_CLOCK)

    for pid, stype in streams.items():
        stats[pid].stream_type = stype
        stats[pid].kind = stream_kind(stype)

    media = [st for st in stats.values() if st.kind in {"video", "audio"}]
    primary_video, primary_audio, av = select_primary_av_pair(stats, program_streams)
    stream_reports = {st.pid: timeline_anomalies(st.pts, st.kind) for st in media}
    cc_errors = sum(st.cc_errors for st in stats.values())
    tei_errors = sum(st.tei_errors for st in stats.values())
    large_gaps = sum(item["large_gaps"] for item in stream_reports.values())
    backward_jumps = sum(item["backward"] for item in stream_reports.values())
    max_gap = max((item["max_gap"] for item in stream_reports.values()), default=0.0)
    duration = max((st.duration() for st in media), default=0.0)
    bitrate_mbit = (path.stat().st_size * 8 / duration / 1_000_000) if duration > 0 else 0.0
    score = (
        sync_errors * 1000
        + tei_errors * 20
        + cc_errors * 8
        + large_gaps * 50
        + backward_jumps * 100
        + max(0.0, av["p95_abs"] - 0.25) * 400
        + max(0.0, max_gap - 2.0) * 10
    )

    return {
        "file": str(path),
        "container": "ts",
        "size_bytes": path.stat().st_size,
        "packet_size": packet_size,
        "sync_offset": offset,
        "sync_ratio": sync_ratio,
        "packet_count": packet_count,
        "payload_packets": total_payload_packets,
        "sync_errors": sync_errors,
        "tei_errors": tei_errors,
        "cc_errors": cc_errors,
        "programs": programs,
        "program_streams": program_streams,
        "streams": streams,
        "duration_seconds": duration,
        "bitrate_mbit": bitrate_mbit,
        "primary_video_pid": primary_video.pid if primary_video else "",
        "primary_audio_pid": primary_audio.pid if primary_audio else "",
        "av": av,
        "large_gaps": large_gaps,
        "backward_jumps": backward_jumps,
        "max_gap_seconds": max_gap,
        "problem_score": round(score, 3),
        "stream_stats": sorted(stats.values(), key=lambda item: item.pid),
        "stream_reports": stream_reports,
    }


def analyze_mkv_with_ffprobe(path: Path) -> dict:
    if not shutil.which("ffprobe"):
        return {
            "file": str(path),
            "container": path.suffix.lstrip(".") or "unknown",
            "size_bytes": path.stat().st_size,
            "error": "ffprobe nicht verfügbar; nur TS-Dateien können nativ analysiert werden",
            "problem_score": 999_999,
        }
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_packets",
        "-show_entries",
        "stream=index,codec_type,codec_name,duration:packet=stream_index,pts_time,dts_time",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600)
    if proc.returncode != 0:
        return {
            "file": str(path),
            "container": path.suffix.lstrip(".") or "unknown",
            "size_bytes": path.stat().st_size,
            "error": proc.stderr.strip() or f"ffprobe exit {proc.returncode}",
            "problem_score": 999_000,
        }
    data = json.loads(proc.stdout)
    stream_meta = {int(s["index"]): s for s in data.get("streams", []) if "index" in s}
    pts_by_stream: dict[int, list[float]] = defaultdict(list)
    for packet in data.get("packets", []):
        try:
            idx = int(packet["stream_index"])
            pts = packet.get("pts_time")
            if pts not in (None, "N/A"):
                pts_by_stream[idx].append(float(pts))
        except (KeyError, ValueError, TypeError):
            continue
    videos = [idx for idx, meta in stream_meta.items() if meta.get("codec_type") == "video" and pts_by_stream.get(idx)]
    audios = [idx for idx, meta in stream_meta.items() if meta.get("codec_type") == "audio" and pts_by_stream.get(idx)]
    videos.sort(key=lambda idx: len(pts_by_stream[idx]), reverse=True)
    audios.sort(key=lambda idx: len(pts_by_stream[idx]), reverse=True)
    stream_reports = {}
    large_gaps = 0
    backward = 0
    max_gap = 0.0
    for idx, values in pts_by_stream.items():
        kind = stream_meta.get(idx, {}).get("codec_type", "unknown")
        report = timeline_anomalies(values, kind)
        stream_reports[idx] = report
        large_gaps += report["large_gaps"]
        backward += report["backward"]
        max_gap = max(max_gap, report["max_gap"])
    av = av_offsets(pts_by_stream[videos[0]] if videos else [], pts_by_stream[audios[0]] if audios else [])
    duration = 0.0
    for values in pts_by_stream.values():
        if len(values) >= 2:
            duration = max(duration, values[-1] - values[0])
    bitrate_mbit = (path.stat().st_size * 8 / duration / 1_000_000) if duration > 0 else 0.0
    score = large_gaps * 50 + backward * 100 + max(0.0, av["p95_abs"] - 0.25) * 400 + max(0.0, max_gap - 2.0) * 10
    return {
        "file": str(path),
        "container": path.suffix.lstrip(".") or "unknown",
        "size_bytes": path.stat().st_size,
        "duration_seconds": duration,
        "bitrate_mbit": bitrate_mbit,
        "primary_video_pid": videos[0] if videos else "",
        "primary_audio_pid": audios[0] if audios else "",
        "av": av,
        "large_gaps": large_gaps,
        "backward_jumps": backward,
        "max_gap_seconds": max_gap,
        "problem_score": round(score, 3),
        "stream_meta": stream_meta,
        "stream_reports": stream_reports,
    }


def verdict(result: dict) -> str:
    if result.get("error"):
        return "FEHLER"
    score = float(result.get("problem_score") or 0)
    if score >= 500:
        return "SCHLECHT"
    if score >= 100:
        return "AUFFÄLLIG"
    if score >= 20:
        return "LEICHT_AUFFÄLLIG"
    return "OK"


def plaintext_report(result: dict) -> str:
    lines = []
    path = Path(result["file"])
    lines.append(f"Qualitycheck: {path.name}")
    lines.append("=" * (14 + len(path.name)))
    lines.append("")
    lines.append(f"Datei: {path}")
    lines.append(f"Container: {result.get('container', '')}")
    lines.append(f"Größe: {result.get('size_bytes', 0)} Bytes")
    lines.append(f"Bewertung: {verdict(result)}")
    lines.append(f"Problem-Score: {result.get('problem_score', 0)}")
    if result.get("error"):
        lines.append(f"Fehler: {result['error']}")
        return "\n".join(lines) + "\n"
    lines.append(f"Dauer aus Zeitstempeln: {human_seconds(float(result.get('duration_seconds') or 0))}")
    lines.append(f"geschätzte Bitrate: {float(result.get('bitrate_mbit') or 0):.3f} Mbit/s")
    lines.append("")
    lines.append("Kurzbefund")
    lines.append("----------")
    lines.append(f"Sync-Fehler: {result.get('sync_errors', 0)}")
    lines.append(f"Transport-Error-Indicator: {result.get('tei_errors', 0)}")
    lines.append(f"Continuity-Counter-Fehler: {result.get('cc_errors', 0)}")
    lines.append(f"große PTS-Lücken: {result.get('large_gaps', 0)}")
    lines.append(f"PTS-Rücksprünge: {result.get('backward_jumps', 0)}")
    lines.append(f"maximale Zeitstempel-Lücke: {human_seconds(float(result.get('max_gap_seconds') or 0))}")
    av = result.get("av") or {}
    lines.append(
        "A/V-Abstand primäre Streams: "
        f"Samples={av.get('samples', 0)}, "
        f"Median={human_seconds(float(av.get('median_abs') or 0))}, "
        f"P95={human_seconds(float(av.get('p95_abs') or 0))}, "
        f"Max={human_seconds(float(av.get('max_abs') or 0))}"
    )
    lines.append("")
    if result.get("container") == "ts":
        lines.append("TS-Struktur")
        lines.append("-----------")
        lines.append(f"Paketgröße: {result.get('packet_size')} Bytes")
        lines.append(f"Sync-Offset: {result.get('sync_offset')}")
        lines.append(f"Sync-Ratio Stichprobe: {float(result.get('sync_ratio') or 0):.6f}")
        lines.append(f"Pakete: {result.get('packet_count', 0)}")
        lines.append(f"Payload-Pakete: {result.get('payload_packets', 0)}")
        lines.append(f"Programme: {result.get('programs', {})}")
        lines.append(f"Streams aus PMT: {result.get('streams', {})}")
        lines.append("")
        lines.append("PID-Details")
        lines.append("-----------")
        for st in result.get("stream_stats", []):
            if st.kind == "unknown" and not (st.cc_errors or st.tei_errors):
                continue
            rep = result.get("stream_reports", {}).get(st.pid, {})
            lines.append(
                f"PID {st.pid}: kind={st.kind}, type={st.stream_type}, packets={st.packets}, "
                f"payload={st.payload_packets}, pes={st.pes_packets}, pts={len(st.pts)}, "
                f"pcr={len(st.pcr)}, cc_errors={st.cc_errors}, tei={st.tei_errors}, "
                f"duration={human_seconds(st.duration())}, "
                f"median_delta={human_seconds(float(rep.get('median_delta') or 0))}, "
                f"p95_delta={human_seconds(float(rep.get('p95_delta') or 0))}, "
                f"max_gap={human_seconds(float(rep.get('max_gap') or 0))}, "
                f"large_gaps={rep.get('large_gaps', 0)}, backward={rep.get('backward', 0)}"
            )
    else:
        lines.append("Container-Streams")
        lines.append("-----------------")
        for idx, meta in sorted((result.get("stream_meta") or {}).items()):
            rep = (result.get("stream_reports") or {}).get(idx, {})
            lines.append(
                f"Stream {idx}: type={meta.get('codec_type')}, codec={meta.get('codec_name')}, "
                f"median_delta={human_seconds(float(rep.get('median_delta') or 0))}, "
                f"p95_delta={human_seconds(float(rep.get('p95_delta') or 0))}, "
                f"max_gap={human_seconds(float(rep.get('max_gap') or 0))}, "
                f"large_gaps={rep.get('large_gaps', 0)}, backward={rep.get('backward', 0)}"
            )
    lines.append("")
    lines.append("Interpretation")
    lines.append("--------------")
    lines.append("Continuity-Counter-Fehler/TEI deuten auf Paketverlust oder beschädigte TS-Pakete hin.")
    lines.append("Große PTS-Lücken oder Rücksprünge deuten auf Unterbrechungen, Reconnects oder fehlerhafte Joins hin.")
    lines.append("A/V-Abstand wird aus PTS-Werten der stärksten Video- und Audiospur geschätzt; im TS gibt es kein einzelnes Metadatenfeld dafür.")
    return "\n".join(lines) + "\n"


def summary_row(result: dict) -> dict:
    av = result.get("av") or {}
    return {
        "problem_score": result.get("problem_score", 0),
        "verdict": verdict(result),
        "file": result.get("file", ""),
        "container": result.get("container", ""),
        "size_bytes": result.get("size_bytes", 0),
        "duration_seconds": f"{float(result.get('duration_seconds') or 0):.3f}",
        "bitrate_mbit": f"{float(result.get('bitrate_mbit') or 0):.3f}",
        "sync_errors": result.get("sync_errors", ""),
        "tei_errors": result.get("tei_errors", ""),
        "cc_errors": result.get("cc_errors", ""),
        "large_gaps": result.get("large_gaps", 0),
        "backward_jumps": result.get("backward_jumps", 0),
        "max_gap_seconds": f"{float(result.get('max_gap_seconds') or 0):.3f}",
        "av_median_abs_seconds": f"{float(av.get('median_abs') or 0):.3f}",
        "av_p95_abs_seconds": f"{float(av.get('p95_abs') or 0):.3f}",
        "av_max_abs_seconds": f"{float(av.get('max_abs') or 0):.3f}",
        "primary_video": result.get("primary_video_pid", ""),
        "primary_audio": result.get("primary_audio_pid", ""),
        "error": result.get("error", ""),
    }


def analyze_file(path: Path) -> dict:
    suffix = path.suffix.lower()
    if suffix == ".ts":
        return analyze_ts(path)
    if suffix in {".mkv", ".mp4"}:
        return analyze_mkv_with_ffprobe(path)
    return {
        "file": str(path),
        "container": suffix.lstrip("."),
        "size_bytes": path.stat().st_size,
        "error": "nicht unterstützter Dateityp",
        "problem_score": 999_999,
    }


def collect_inputs(paths: Iterable[Path], recursive: bool) -> list[Path]:
    result: list[Path] = []
    for path in paths:
        if path.is_dir():
            globber = path.rglob if recursive else path.glob
            result.extend(p for p in globber("*") if p.suffix.lower() in {".ts", ".mkv", ".mp4"} and p.is_file())
        elif path.is_file():
            result.append(path)
    return sorted(set(result))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analysiert DVB/MPEG-TS-Aufnahmen auf Paketverlust, Zeitstempel-Lücken und A/V-Sync-Probleme.")
    parser.add_argument("paths", nargs="+", type=Path, help="TS/MKV-Datei oder Verzeichnis")
    parser.add_argument("--recursive", action="store_true", help="Verzeichnisse rekursiv durchsuchen")
    parser.add_argument("--csv", type=Path, help="CSV-Zusammenfassung schreiben")
    parser.add_argument("--no-report", action="store_true", help="keine .qualitycheck-Dateien neben den Aufnahmen schreiben")
    args = parser.parse_args(argv)

    files = collect_inputs(args.paths, args.recursive)
    if not files:
        print("Keine unterstützten Dateien gefunden.", file=sys.stderr)
        return 2

    rows = []
    for index, path in enumerate(files, 1):
        print(f"[{index}/{len(files)}] {path}", file=sys.stderr)
        try:
            result = analyze_file(path)
        except Exception as exc:  # pragma: no cover - defensive CLI boundary
            result = {
                "file": str(path),
                "container": path.suffix.lstrip("."),
                "size_bytes": path.stat().st_size if path.exists() else 0,
                "error": f"{type(exc).__name__}: {exc}",
                "problem_score": 999_500,
            }
        if not args.no_report:
            path.with_name(path.name + ".qualitycheck").write_text(plaintext_report(result), encoding="utf-8")
        rows.append(summary_row(result))

    rows.sort(key=lambda row: float(row["problem_score"]), reverse=True)
    if args.csv:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    else:
        writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
