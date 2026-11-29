#!/usr/bin/env python3
"""
Concox V5 (JM-VG03) TCP protocol listener — Docker-ready, stdlib only.

Accepts binary Concox V5 frames over TCP, ACKs login/heartbeat/alarm within
protocol time limits, decodes GPS positions, and stores everything in SQLite.

Config via environment variables:
    PORT     TCP listen port   (default 5023)
    DB_PATH  SQLite file path  (default ./tracker.db; /data/tracker.db in Docker)

Run locally:   python server.py
Run in Docker: docker compose up -d --build   (see Dockerfile / docker-compose.yml)
"""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "5023"))
DB_PATH = os.environ.get("DB_PATH", "tracker.db")

START1, START2, STOP = b"\x78\x78", b"\x79\x79", b"\x0d\x0a"
log = logging.getLogger("concox")


# ---------------------------------------------------------------------------
# CRC-ITU (CRC-16/X-25): init 0xFFFF, reflected poly 0x8408, final complement.
# Verified against every example frame in the Concox V5 datasheet.
# ---------------------------------------------------------------------------
def crc_itu(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


# ---------------------------------------------------------------------------
# TCP stream framing: pop complete frames, resync past garbage.
# Supports 0x7878 (1-byte length) and 0x7979 (2-byte length) variants.
# ---------------------------------------------------------------------------
def extract_frame(buf: bytearray):
    i1, i2 = buf.find(START1), buf.find(START2)
    starts = [i for i in (i1, i2) if i >= 0]
    if not starts:
        keep = 1 if buf and buf[-1] in (0x78, 0x79) else 0
        del buf[:len(buf) - keep]
        return None
    i = min(starts)
    if i:
        log.warning("resync: dropped %d garbage byte(s)", i)
        del buf[:i]
    len_size = 2 if buf[:2] == START2 else 1
    header = 2 + len_size
    if len(buf) < header:
        return None
    length = int.from_bytes(buf[2:header], "big")
    total = header + length + 2                      # + stop bits
    if len(buf) < total:
        return None
    frame = bytes(buf[:total])
    del buf[:total]
    return frame


def split_frame(frame: bytes):
    """Validate stop bits, length and CRC. -> (proto, content, serial) or None."""
    if frame[-2:] != STOP:
        return None
    len_size = 2 if frame[:2] == START2 else 1
    header = 2 + len_size
    body = frame[header:-2]                          # proto + content + serial
    if len(body) != int.from_bytes(frame[2:header], "big"):
        return None
    if crc_itu(frame[2:-4]) != int.from_bytes(frame[-4:-2], "big"):
        log.warning("CRC mismatch, dropping frame: %s", frame.hex(" "))
        return None
    return body[0], body[1:-2], int.from_bytes(body[-2:], "big")


# ---------------------------------------------------------------------------
# Server responses
# ---------------------------------------------------------------------------
def ack(proto: int, serial: int) -> bytes:
    """Standard ACK: length 0x05, same protocol number, echoed serial, CRC."""
    body = bytes([0x05, proto]) + serial.to_bytes(2, "big")
    return START1 + body + crc_itu(body).to_bytes(2, "big") + STOP


def time_reply(serial: int) -> bytes:
    """0x8A time calibration response with current UTC (optional but useful)."""
    now = datetime.now(timezone.utc)
    body = bytes([0x0B, 0x8A, now.year - 2000, now.month, now.day,
                  now.hour, now.minute, now.second]) + serial.to_bytes(2, "big")
    return START1 + body + crc_itu(body).to_bytes(2, "big") + STOP


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------
def parse_location(content: bytes):
    """0x22 GPS location -> dict, or None if too short."""
    if len(content) < 29:
        return None
    y, mo, d, h, mi, s = content[0:6]
    b1, b2 = content[16], content[17]                # course/status word
    lat = int.from_bytes(content[7:11], "big") / 1_800_000
    lng = int.from_bytes(content[11:15], "big") / 1_800_000
    if not b1 & 0x04:
        lat = -lat                                   # bit2: 1=North 0=South
    if b1 & 0x08:
        lng = -lng                                   # bit3: 0=East  1=West
    return {
        "ts_device": datetime(2000 + y, mo, d, h, mi, s, tzinfo=timezone.utc),
        "satellites": content[6] & 0x0F,
        "lat": lat, "lng": lng, "speed": content[15],
        "course": ((b1 & 0x03) << 8) | b2,
        "fix": bool(b1 & 0x10), "realtime": not b1 & 0x20,
        "acc": content[26] == 0x01, "upload_mode": content[27],
    }


def terminal_info_bits(byte: int) -> dict:
    return {
        "oil_cut": bool(byte & 0x80), "gps_on": bool(byte & 0x40),
        "charging": bool(byte & 0x04), "acc": bool(byte & 0x02),
        "defense": bool(byte & 0x01),
    }


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS devices(
    imei TEXT PRIMARY KEY, model TEXT, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS positions(
    id INTEGER PRIMARY KEY, imei TEXT, ts_device TEXT, ts_server TEXT,
    lat REAL, lng REAL, speed REAL, course INTEGER, satellites INTEGER,
    fix INTEGER, acc INTEGER, upload_mode INTEGER, raw TEXT);
CREATE TABLE IF NOT EXISTS heartbeats(
    id INTEGER PRIMARY KEY, imei TEXT, ts_server TEXT, info INTEGER,
    acc INTEGER, charging INTEGER, gps_on INTEGER, oil_cut INTEGER,
    defense INTEGER, battery INTEGER, gsm INTEGER, ext_voltage REAL);
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY, imei TEXT, ts_server TEXT, kind TEXT,
    source TEXT, lat REAL, lng REAL);
""")
db.commit()

STATE = {}          # per-IMEI runtime state: last known ACC


def touch_device(imei: str, model: str = ""):
    db.execute("""INSERT INTO devices(imei, model, first_seen, last_seen)
                  VALUES(?,?,?,?)
                  ON CONFLICT(imei) DO UPDATE SET last_seen=excluded.last_seen,
                    model=CASE WHEN excluded.model!='' THEN excluded.model
                               ELSE devices.model END""",
               (imei, model, now_iso(), now_iso()))
    db.commit()


def note_acc(imei: str, acc: bool, source: str, lat=None, lng=None):
    """Raise a deduplicated ignition alert only on real transitions."""
    st = STATE.setdefault(imei, {"acc": None})
    if st["acc"] is not None and st["acc"] != acc:
        kind = "ignition_on" if acc else "ignition_off"
        db.execute("INSERT INTO alerts(imei,ts_server,kind,source,lat,lng) "
                   "VALUES(?,?,?,?,?,?)", (imei, now_iso(), kind, source, lat, lng))
        db.commit()
        log.info("ALERT imei=%s %s (source=%s)", imei, kind, source)
    st["acc"] = acc


# ---------------------------------------------------------------------------
# Per-frame dispatch
# ---------------------------------------------------------------------------
def handle_frame(proto: int, content: bytes, serial: int, frame: bytes, writer, imei: str):
    if proto == 0x01:                                # LOGIN — reply < 5 s!
        if len(content) >= 8:
            imei = content[0:8].hex().lstrip("0")
            model = content[8:10].hex() if len(content) >= 10 else ""
            touch_device(imei, model)
            log.info("LOGIN imei=%s model=0x%s serial=%d", imei, model, serial)
        writer.write(ack(0x01, serial))
        return imei

    if proto in (0x13, 0x23):                        # HEARTBEAT
        bits = ext_v = None
        batt = gsm = None
        if proto == 0x13 and len(content) >= 3:
            bits = terminal_info_bits(content[0])
            batt, gsm = content[1], content[2]
        elif proto == 0x23 and len(content) >= 4:
            bits = terminal_info_bits(content[0])
            ext_v = int.from_bytes(content[1:3], "big") / 100
            gsm = content[3]
        if bits:
            db.execute("INSERT INTO heartbeats(imei,ts_server,info,acc,charging,"
                       "gps_on,oil_cut,defense,battery,gsm,ext_voltage) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (imei, now_iso(), content[0], bits["acc"], bits["charging"],
                        bits["gps_on"], bits["oil_cut"], bits["defense"],
                        batt, gsm, ext_v))
            db.commit()
            log.info("HEARTBEAT imei=%s acc=%s batt=%s gsm=%s",
                     imei, bits["acc"], batt, gsm)
            note_acc(imei, bits["acc"], "heartbeat_bit1")
            touch_device(imei)
        writer.write(ack(proto, serial))
        return imei

    if proto == 0x22:                                # GPS LOCATION — no reply
        p = parse_location(content)
        if p:
            db.execute("INSERT INTO positions(imei,ts_device,ts_server,lat,lng,"
                       "speed,course,satellites,fix,acc,upload_mode,raw) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (imei, p["ts_device"].isoformat(), now_iso(), p["lat"],
                        p["lng"], p["speed"], p["course"], p["satellites"],
                        p["fix"], p["acc"], p["upload_mode"], frame.hex(" ")))
            db.commit()
            log.info("POSITION imei=%s %.6f,%.6f %dkm/h sats=%d fix=%s acc=%s",
                     imei, p["lat"], p["lng"], p["speed"], p["satellites"],
                     p["fix"], p["acc"])
            note_acc(imei, p["acc"], "location_acc_byte", p["lat"], p["lng"])
            touch_device(imei)
        return imei

    if proto in (0x26, 0x27):                        # ALARM (GPS)
        if len(content) >= 32:
            code, lang = content[30], content[31]
            lat = int.from_bytes(content[7:11], "big") / 1_800_000
            lng = int.from_bytes(content[11:15], "big") / 1_800_000
            kind = {0xFE: "ignition_on", 0xFF: "ignition_off"}.get(code, f"alarm_0x{code:02X}")
            log.info("ALARM imei=%s code=0x%02X (%s) lang=0x%02X", imei, code, kind, lang)
            db.execute("INSERT INTO alerts(imei,ts_server,kind,source,lat,lng) "
                       "VALUES(?,?,?,?,?,?)",
                       (imei, now_iso(), kind, f"alarm_0x{code:02X}", lat, lng))
            db.commit()
            if code in (0xFE, 0xFF):
                STATE.setdefault(imei, {"acc": None})["acc"] = (code == 0xFE)
            touch_device(imei)
            if lang != 0x00:                         # 0x00 = "no reply needed"
                writer.write(ack(proto, serial))
        else:
            writer.write(ack(proto, serial))
        return imei

    if proto == 0x19:                                # ALARM (LBS only) — mirror 0x26 ACK
        if len(content) >= 13:
            code, lang = content[11], content[12]
            log.info("ALARM-LBS imei=%s code=0x%02X", imei, code)
            db.execute("INSERT INTO alerts(imei,ts_server,kind,source,lat,lng) "
                       "VALUES(?,?,?,?,?,?)",
                       (imei, now_iso(), f"alarm_0x{code:02X}", "alarm_lbs_0x19", None, None))
            db.commit()
            if lang != 0x00:
                writer.write(ack(proto, serial))
        return imei

    if proto == 0x8A:                                # TIME REQUEST — answer with UTC
        writer.write(time_reply(serial))
        log.info("TIME-REQ imei=%s (answered with UTC)", imei)
        return imei

    if proto == 0x28:
        log.info("LBS-MULTI imei=%s (%d bytes, no reply)", imei, len(content))
        return imei
    if proto == 0x94:
        log.info("INFO-0x94 imei=%s type=0x%02X (no reply)",
                 imei, content[0] if content else 0)
        return imei

    log.info("proto 0x%02X imei=%s (no reply sent)", proto, imei)
    return imei


# ---------------------------------------------------------------------------
# One device connection
# ---------------------------------------------------------------------------
async def handle(reader, writer):
    addr = writer.get_extra_info("peername")
    log.info("connection from %s", addr)
    buf, imei, pkts = bytearray(), "?", 0
    try:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            buf.extend(data)
            while (frame := extract_frame(buf)) is not None:
                parsed = split_frame(frame)
                if parsed is None:
                    continue
                proto, content, serial = parsed
                pkts += 1
                try:
                    imei = handle_frame(proto, content, serial, frame, writer, imei)
                except Exception:
                    log.exception("frame error proto=0x%02X", proto)
                await writer.drain()
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    finally:
        log.info("disconnected %s (imei=%s, %d packets)", addr, imei, pkts)
        writer.close()


async def main():
    server = await asyncio.start_server(handle, HOST, PORT)
    log.info("Concox V5 listener ready on %s:%d  (db=%s)", HOST, PORT, DB_PATH)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())