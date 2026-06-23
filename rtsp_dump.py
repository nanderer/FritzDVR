#!/usr/bin/env python3
"""Record SAT>IP RTP payloads directly as an MPEG transport stream."""

from __future__ import annotations

import argparse
import random
import re
import signal
import socket
import struct
import sys
import time
from pathlib import Path
from urllib.parse import urlparse


stopping = False


def request_stop(_signum, _frame):
    global stopping
    stopping = True


def udp_pair(buffer_size: int, local_ip: str):
    for _ in range(500):
        port = random.randrange(5000, 30000, 2)
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for sock in (rtp, rtcp):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer_size)
            rtp.bind((local_ip, port))
            rtcp.bind((local_ip, port + 1))
            rtp.settimeout(1)
            rtcp.setblocking(False)
            return rtp, rtcp, port
        except OSError:
            rtp.close()
            rtcp.close()
    raise RuntimeError("Kein freies RTP-Portpaar")


class RTSP:
    def __init__(self, url: str, local_ip: str | None = None):
        parsed = urlparse(url)
        if parsed.scheme != "rtsp" or not parsed.hostname:
            raise ValueError("Ungültige RTSP-URL")
        self.url = url
        self.host = parsed.hostname
        source_address = (local_ip, 0) if local_ip else None
        self.sock = socket.create_connection((self.host, parsed.port or 554), timeout=10, source_address=source_address)
        self.sock.settimeout(10)
        self.cseq = 0
        self.session = ""

    def request(
        self,
        method: str,
        target: str | None = None,
        extra: dict | None = None,
        include_session: bool = True,
    ):
        self.cseq += 1
        headers = {"CSeq": str(self.cseq), "User-Agent": "Lavf59.27.100"}
        if self.session and include_session:
            headers["Session"] = self.session
        if extra:
            headers.update(extra)
        message = f"{method} {target or self.url} RTSP/1.0\r\n"
        message += "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n"
        self.sock.sendall(message.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            block = self.sock.recv(4096)
            if not block:
                raise ConnectionError("RTSP-Verbindung geschlossen")
            data += block
        head, body = data.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1])
        response = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                response[key.lower()] = value.strip()
        length = int(response.get("content-length", 0))
        while len(body) < length:
            body += self.sock.recv(length - len(body))
        if not 200 <= status < 300:
            raise RuntimeError(f"RTSP {method}: {status}")
        if response.get("session"):
            self.session = response["session"].split(";", 1)[0]
        return response, body[:length]

    def close(self):
        try:
            if self.session:
                self.request("TEARDOWN")
        except Exception:
            pass
        self.sock.close()


def payload(packet: bytes):
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    offset = 12 + 4 * (packet[0] & 15)
    if packet[0] & 0x10:
        if len(packet) < offset + 4:
            return None
        offset += 4 + struct.unpack_from("!H", packet, offset + 2)[0] * 4
    end = len(packet)
    if packet[0] & 0x20 and packet[-1] <= end - offset:
        end -= packet[-1]
    data = packet[offset:end]
    if not data or len(data) % 188 or data[0] != 0x47:
        return None
    return struct.unpack_from("!H", packet, 2)[0], struct.unpack_from("!I", packet, 8)[0], data


def receiver_report(ours: int, source: int, sequence: int):
    return struct.pack("!BBHIIIIIII", 0x81, 201, 7, ours, source, 0, sequence, 0, 0, 0)


def record(url: str, output: Path, duration: int, buffer_size: int, local_ip: str | None):
    bind_ip = local_ip or "0.0.0.0"
    rtp, rtcp, port = udp_pair(buffer_size, bind_ip)
    rtsp = RTSP(url, local_ip)
    started = time.monotonic()
    last_keepalive = started
    last_report = 0.0
    last_flush = started
    ours = random.getrandbits(32)
    source = sequence = packets = 0
    server_rtcp = None
    try:
        rtsp.request("OPTIONS")
        rtsp.request("DESCRIBE", extra={"Accept": "application/sdp"})
        headers, _ = rtsp.request(
            "SETUP", url.rstrip("/") + "/stream=1",
            {"Transport": f"RTP/AVP/UDP;unicast;client_port={port}-{port + 1}"},
        )
        match = re.search(r"server_port=(\d+)-(\d+)", headers.get("transport", ""))
        print(
            f"session={rtsp.session} local_ip={local_ip or 'default'} client_port={port}-{port + 1} transport={headers.get('transport', '')}",
            file=sys.stderr,
            flush=True,
        )
        if match:
            rtp.sendto(b"", (rtsp.host, int(match.group(1))))
            server_rtcp = (rtsp.host, int(match.group(2)))
            rtcp.sendto(b"", server_rtcp)
        rtsp.request("PLAY", extra={"Range": "npt=0.000-"})
        with output.open("wb", buffering=1024 * 1024) as target:
            while not stopping and time.monotonic() - started < duration:
                now = time.monotonic()
                if now - last_keepalive >= 20:
                    rtsp.request("OPTIONS", include_session=False)
                    last_keepalive = now
                if server_rtcp and source and now - last_report >= 1:
                    rtcp.sendto(receiver_report(ours, source, sequence), server_rtcp)
                    last_report = now
                if now - last_flush >= 1:
                    target.flush()
                    last_flush = now
                try:
                    parsed = payload(rtp.recv(65536))
                except socket.timeout:
                    continue
                if parsed:
                    sequence, source, data = parsed
                    target.write(data)
                    packets += 1
        if not packets:
            raise RuntimeError("Keine MPEG-TS-Pakete empfangen")
    finally:
        rtsp.close()
        rtp.close()
        rtcp.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--duration", required=True, type=int)
    parser.add_argument("--buffer-size", type=int, default=8 * 1024 * 1024)
    parser.add_argument("--local-ip")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    record(args.url, args.output, args.duration, args.buffer_size, args.local_ip)


if __name__ == "__main__":
    main()
