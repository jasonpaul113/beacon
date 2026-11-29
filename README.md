# Truck Tracker — Concox V5 (JM-VG03) self-hosted listener

Self-hosted GPS tracking for a single truck: a Python (stdlib-only) TCP protocol
server that speaks the Concox V5 binary protocol, validates CRC-ITU, ACKs
login/heartbeat/alarm within protocol time limits, decodes GPS positions and
stores everything in SQLite. Docker-ready for VPS deployment.

## Repo layout
- `server.py`          — protocol listener (TCP :5023 → SQLite)
- `simulator.py`       — fake tracker for end-to-end tests (real datasheet frames)
- `Dockerfile`         — slim python image, zero pip dependencies
- `docker-compose.yml` — restart policy + named volume for the DB
- `docs/`              — PRD + device manual + protocol datasheet (CONFIDENTIAL)

## Run locally
    python server.py
    python simulator.py          # second terminal

## Run with Docker
    docker compose up -d --build
    docker compose logs -f

## Deploy to a VPS
1. Ubuntu VPS with a public IP; open TCP 5023 (provider firewall + `ufw allow 5023/tcp`).
2. `curl -fsSL https://get.docker.com | sudo sh`
3. Copy this repo to `/opt/tracker` (`git clone` or `scp`).
4. `cd /opt/tracker && docker compose up -d --build`
5. SMS the tracker: `SERVER,0,<VPS_IP>,5023,0#`
6. Verify: `docker compose logs -f` → `LOGIN imei=869925075405090`

## Device provisioning (SMS to the tracker's SIM)
- `APN,name#`            — only if GPRS doesn't auto-attach
- `SERVER,0,ip,port,0#`  — mode 0 = IP, mode 1 = domain
- `TIMER,10,300#`        — optional (factory default is 10,10)
- `GPRSSET#` / `STATUS#` — verify settings took

## Query the database
    docker exec concox-listener python -c "import sqlite3;d=sqlite3.connect('/data/tracker.db');[print(r) for r in d.execute('select ts_device,lat,lng,speed,acc from positions order by id desc limit 5')]"

## Protocol cheat-sheet
| Packet | Meaning | Server reply |
|---|---|---|
| 0x01 login | IMEI (BCD), model code, tz word | ACK < 5 s (3 misses → device reboots) |
| 0x13 heartbeat | status bits, battery 0–6, GSM 0–4 | ACK (echo serial) |
| 0x22 location | UTC, sats, lat/lng ÷1,800,000, speed, course, ACC | none |
| 0x26 alarm | 0xFE ignition ON / 0xFF OFF, SOS, vibration… | ACK unless lang byte 2 = 0x00 |

> **Confidential:** `docs/` contains vendor-confidential material and device
> identifiers. Keep this repository **private**.