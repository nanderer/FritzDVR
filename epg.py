from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass


UTC = dt.timezone.utc


@dataclass(frozen=True)
class EpgEvent:
    service_id: int
    event_id: int
    start_ts: int
    end_ts: int
    title: str
    subtitle: str
    description: str
    language: str
    content_code: int | None


_COMBINING = {
    0xC1: "\u0300",  # grave
    0xC2: "\u0301",  # acute
    0xC3: "\u0302",  # circumflex
    0xC4: "\u0303",  # tilde
    0xC5: "\u0304",  # macron
    0xC6: "\u0306",  # breve
    0xC7: "\u0307",  # dot above
    0xC8: "\u0308",  # diaeresis
    0xCA: "\u030A",  # ring
    0xCB: "\u0327",  # cedilla
    0xCD: "\u030B",  # double acute
    0xCE: "\u0328",  # ogonek
    0xCF: "\u030C",  # caron
}


def decode_dvb_text(raw: bytes) -> str:
    if not raw:
        return ""
    encoding = "iso-8859-1"
    offset = 0
    if raw[0] == 0x15:
        encoding, offset = "utf-8", 1
    elif raw[0] == 0x11:
        encoding, offset = "utf-16-be", 1
    elif raw[0] == 0x10 and len(raw) >= 3:
        encoding, offset = f"iso-8859-{raw[2]}", 3
    elif 0x01 <= raw[0] <= 0x0B:
        # EN 300 468: 0x01 maps to ISO-8859-5 and 0x0B to ISO-8859-15.
        encoding, offset = f"iso-8859-{raw[0] + 4}", 1

    payload = raw[offset:]
    if offset:
        try:
            text = payload.decode(encoding, errors="replace")
        except LookupError:
            text = payload.decode("iso-8859-1", errors="replace")
    else:
        chars: list[str] = []
        i = 0
        while i < len(payload):
            byte = payload[i]
            if byte in _COMBINING and i + 1 < len(payload):
                base = bytes([payload[i + 1]]).decode("iso-8859-1", errors="replace")
                chars.append(unicodedata.normalize("NFC", base + _COMBINING[byte]))
                i += 2
                continue
            if byte in (0x8A, 0x0A):
                chars.append("\n")
            elif byte == 0xA0:
                chars.append(" ")
            elif byte >= 0x20 and not 0x80 <= byte <= 0x9F:
                chars.append(bytes([byte]).decode("iso-8859-1", errors="replace"))
            i += 1
        text = "".join(chars)

    # EN 300 468 uses 0x8A as an explicit line break. When an encoding
    # selector is present, Python's ISO decoder otherwise preserves it as a
    # C1 control character instead of turning it into a visible paragraph.
    text = text.replace("\u008a", "\n").replace("\u0000", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


def _build_crc_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        crc = value << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
        table.append(crc)
    return tuple(table)


_CRC_TABLE = _build_crc_table()


def _mpeg_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def iter_eit_sections(data: bytes):
    pos = 0
    limit = len(data)
    while pos + 18 <= limit:
        table_id = data[pos]
        if not 0x4E <= table_id <= 0x6F or data[pos + 1] & 0xB0 != 0xB0:
            pos += 1
            continue
        section_length = ((data[pos + 1] & 0x0F) << 8) | data[pos + 2]
        total = 3 + section_length
        if section_length < 15 or total > 4096 or pos + total > limit:
            pos += 1
            continue
        # Reject accidental table-id bytes inside descriptor text before doing CRC work.
        if not (data[pos + 5] & 0x01) or data[pos + 6] > data[pos + 7]:
            pos += 1
            continue
        if data[pos + 12] < data[pos + 6] or not 0x4E <= data[pos + 13] <= 0x6F:
            pos += 1
            continue
        section = data[pos : pos + total]
        if _mpeg_crc32(section) != 0:
            pos += 1
            continue
        yield section
        pos += total


def extract_eit_sections_from_ts(data: bytes) -> bytes:
    """Extract complete DVB EIT PSI sections from MPEG-TS PID 0x12."""
    sections: list[bytes] = []
    buffer = bytearray()

    def drain():
        nonlocal buffer
        while len(buffer) >= 3:
            if buffer[0] == 0xFF:
                buffer.clear()
                return
            section_length = ((buffer[1] & 0x0F) << 8) | buffer[2]
            total = 3 + section_length
            if section_length < 15 or total > 4096:
                del buffer[0]
                continue
            if len(buffer) < total:
                return
            sections.append(bytes(buffer[:total]))
            del buffer[:total]

    for offset in range(0, len(data) - 187, 188):
        packet = data[offset : offset + 188]
        if packet[0] != 0x47:
            continue
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        if pid != 0x12:
            continue
        payload_unit_start = bool(packet[1] & 0x40)
        adaptation_control = (packet[3] >> 4) & 0x03
        if adaptation_control not in (1, 3):
            continue
        payload_pos = 4
        if adaptation_control == 3:
            if payload_pos >= len(packet):
                continue
            payload_pos += 1 + packet[payload_pos]
        if payload_pos >= len(packet):
            continue
        payload = packet[payload_pos:]
        if payload_unit_start:
            pointer = payload[0]
            rest = payload[1:]
            if pointer:
                buffer.extend(rest[:pointer])
                drain()
            buffer.clear()
            payload = rest[pointer:]
        buffer.extend(payload)
        drain()
    return b"".join(sections)


def _bcd(byte: int) -> int:
    return (byte >> 4) * 10 + (byte & 0x0F)


def _parse_start(raw: bytes) -> int | None:
    if len(raw) != 5 or raw == b"\xff" * 5:
        return None
    mjd = int.from_bytes(raw[:2], "big")
    try:
        date = dt.date(1858, 11, 17) + dt.timedelta(days=mjd)
        value = dt.datetime(date.year, date.month, date.day, _bcd(raw[2]), _bcd(raw[3]), _bcd(raw[4]), tzinfo=UTC)
    except ValueError:
        return None
    return int(value.timestamp())


def _parse_duration(raw: bytes) -> int:
    if len(raw) != 3:
        return 0
    return _bcd(raw[0]) * 3600 + _bcd(raw[1]) * 60 + _bcd(raw[2])


def _parse_descriptors(data: bytes):
    title = ""
    subtitle = ""
    language = ""
    extended: dict[int, str] = {}
    content_code = None
    pos = 0
    while pos + 2 <= len(data):
        tag, length = data[pos], data[pos + 1]
        body = data[pos + 2 : pos + 2 + length]
        if len(body) != length:
            break
        if tag == 0x4D and length >= 5:
            language = body[:3].decode("ascii", errors="ignore")
            name_len = body[3]
            if 4 + name_len < len(body):
                title = decode_dvb_text(body[4 : 4 + name_len])
                text_len_pos = 4 + name_len
                text_len = body[text_len_pos]
                subtitle = decode_dvb_text(body[text_len_pos + 1 : text_len_pos + 1 + text_len])
        elif tag == 0x4E and length >= 6:
            descriptor_number = body[0] >> 4
            if not language:
                language = body[1:4].decode("ascii", errors="ignore")
            items_len = body[4]
            text_pos = 5 + items_len
            if text_pos < len(body):
                text_len = body[text_pos]
                extended[descriptor_number] = decode_dvb_text(body[text_pos + 1 : text_pos + 1 + text_len])
        elif tag == 0x54 and length >= 2:
            content_code = body[0] >> 4
        pos += 2 + length
    # Extended-event descriptors are consecutive chunks of one text. Adding
    # a separator here corrupts words when a descriptor ends mid-word.
    description = "".join(extended[key] for key in sorted(extended) if extended[key]).strip()
    return title, subtitle, description, language, content_code


def parse_eit(data: bytes) -> tuple[list[EpgEvent], dict[str, int]]:
    events: dict[tuple[int, int, int], EpgEvent] = {}
    section_count = 0
    for section in iter_eit_sections(data):
        section_count += 1
        service_id = int.from_bytes(section[3:5], "big")
        pos = 14
        end = len(section) - 4
        while pos + 12 <= end:
            event_id = int.from_bytes(section[pos : pos + 2], "big")
            start_ts = _parse_start(section[pos + 2 : pos + 7])
            duration = _parse_duration(section[pos + 7 : pos + 10])
            descriptors_len = ((section[pos + 10] & 0x0F) << 8) | section[pos + 11]
            next_pos = pos + 12 + descriptors_len
            if next_pos > end:
                break
            if start_ts is not None and duration > 0:
                title, subtitle, description, language, content_code = _parse_descriptors(section[pos + 12 : next_pos])
                if title:
                    event = EpgEvent(
                        service_id=service_id,
                        event_id=event_id,
                        start_ts=start_ts,
                        end_ts=start_ts + duration,
                        title=title,
                        subtitle=subtitle,
                        description=description,
                        language=language,
                        content_code=content_code,
                    )
                    key = (service_id, event_id, start_ts)
                    previous = events.get(key)
                    if previous is None or len(event.description) > len(previous.description):
                        events[key] = event
            pos = next_pos
    return list(events.values()), {"sections": section_count, "events": len(events)}
