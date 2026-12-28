# DriveWatch - centralized Danfoss drive monitoring

Read-only remote condition monitoring for a Danfoss FC-302 5.5 kW drive, built from
the existing DIA_2027 prototype. A Raspberry Pi 3 Model B V1.2 at the bench samples
a DS18B20 and an MPU6050 (Modbus RTU to follow when the RS-485 adapter arrives),
queues every message locally, and uploads it over HTTPS to a FastAPI service on
Render. Telemetry is stored in Supabase Postgres and shown on a small web dashboard.

**This service cannot start, stop, reset or write to the drive.** It only reads
approved holding registers and local sensors.

```
                    Bench / plant                         Cloud
+------------------------------+          +-----------------------------------+
|  Danfoss FC 301/302          |          |  Render web service (FastAPI)     |
|  RS-485: 68(+), 69(-), 61    |          |    /            dashboard         |
|          |                   |          |    /api/v1/...  JSON API          |
|  USB-RS485 / RS485 HAT       |  HTTPS   |    X-Gateway-Token on ingest      |
|          |                   | -------> |             |                     |
|  Raspberry Pi 3 Model B V1.2 |          |             v                     |
|    Modbus poll (5 s, later)  |          |  Supabase Postgres                |
|    DS18B20 motor housing     |          |    telemetry (wide row / upload)  |
|    MPU6050 vibration features|          |    events, audit_log              |
|    SQLite outbox (queue)     |          |    notification_log               |
+------------------------------+          +-----------------------------------+
```

The SQLite outbox lives on the Pi only. Render's filesystem is ephemeral, so the
cloud database is Supabase (Postgres). Locally, the same app falls back to SQLite
so the dashboard can be run on a laptop with no infrastructure.

## Repository layout

| Path | Purpose |
| --- | --- |
| `app.py` | FastAPI ingestion, dashboard API, rules, seeding |
| `db.py` | Postgres/SQLite abstraction (one query dialect) |
| `schema.sql` | Supabase/Postgres DDL (applied automatically on boot) |
| `signals.py` | Canonical signal names, columns and units |
| `rules.py` | Declarative cloud condition limits (prototype values) |
| `notify.py` | Optional Telegram / webhook alerts |
| `static/` | Dashboard (plain HTML/CSS/JS) |
| `edge/gateway.py` | Read-only Pi gateway: Modbus + sensors + outbox + upload |
| `edge/sensors/mpu6050_features.py` | Vibration feature daemon (RMS, crest, dominant Hz) |
| `edge/sensors/ds18b20_read.py` | 1-Wire sensor discovery / read helper |
| `edge/tools/modbus_probe.py` | Read-only register verification tool |
| `edge/config.example.json` | Gateway configuration with planned registers |
| `edge/pi3-sensors-only.json` | Physical sensors-only config for the Pi 3 (no Modbus yet) |
| `edge/pi3-drive.json` | Pi 3 physical config template including Modbus (verify addresses/scales first) |
| `edge/laptop.simulation.json` | Simulation config for a laptop |
| `render.yaml` | Render blueprint |
| `tools/smoke_test.py` | End-to-end API smoke test |
| `docs/DEPLOY_RENDER_SUPABASE.md` | Cloud deployment runbook |
| `docs/BENCH_BRINGUP.md` | Wiring, drive parameters, sensor and acceptance tests |

## Quick start (laptop, SQLite, no cloud)

```powershell
cd C:\Users\lenovo\Documents\open code\danfoss_oc
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app:app --reload
```

Open http://127.0.0.1:8000. On first start the app creates `data/monitoring.db`
and seeds a 12-hour demo fleet. Every seeded/edge-simulated drive is marked
`SIMULATED` in the UI (`SIM` tag) and in its `source` field.

Useful local actions:

```powershell
# insert one simulated sample for each demo drive
curl.exe -X POST http://127.0.0.1:8000/api/v1/demo/tick

# run the end-to-end test
python tools\smoke_test.py --base-url http://127.0.0.1:8000
```

To run a gateway in simulation mode on the laptop (exercises the real queue and
upload path), keep the server running in one terminal and use:

```powershell
python edge\gateway.py --config edge\laptop.simulation.json
```

## Cloud deployment in one paragraph

Create a Supabase project and copy the **transaction pooler** connection string
(port 6543, `?sslmode=require`). Push this repository to GitHub, create a Render
Blueprint from `render.yaml`, and set `DATABASE_URL`, `GATEWAY_INGEST_TOKEN`, and
optionally `DASHBOARD_USER`/`DASHBOARD_PASSWORD`. The app creates its tables on
first boot. Full click-by-click steps, including the Pi service installation, are
in [`docs/DEPLOY_RENDER_SUPABASE.md`](docs/DEPLOY_RENDER_SUPABASE.md).

Free-tier realities, accepted for this prototype:

- Render sleeps after ~15 minutes idle; the next request waits 30-60 s.
- Supabase pauses after ~7 days of inactivity (the gateway normally prevents this).
- No automatic Supabase backups; the Pi outbox protects against short outages only.
- Use a 14-30 day retention window to stay inside 500 MB (5 s sampling is roughly
  6-9 MB/day per drive including indexes).

## Edge gateway

Bench setup, wiring and acceptance tests: [`docs/BENCH_BRINGUP.md`](docs/BENCH_BRINGUP.md).

```bash
# on the Pi, after copying edge/ and installing dependencies
python3 edge/tools/modbus_probe.py --port /dev/ttyUSB0 --parameter 16-14 --parameter 16-13
python3 edge/sensors/ds18b20_read.py --list
python3 edge/sensors/mpu6050_features.py --once 3 --print
python3 edge/gateway.py --config /etc/fc301-gateway/config.json --once
```

The planned Modbus readouts (verify on the real drive first - see below):

| Signal | Danfoss parameter | Register (parameter x 10) | Kind | Scale |
| --- | --- | --- | --- | --- |
| Status word | 16-03 | 16030 | uint16 | - |
| Power [kW] | 16-10 | 16100 | uint16 | 0.01 |
| Output voltage | 16-12 | 16120 | uint16 | 0.1 |
| Output frequency | 16-13 | 16130 | uint16 | 0.01 |
| Output current | 16-14 | 16140 | uint16 | 0.01 |
| Speed [rpm] | 16-17 | 16170 | uint16 | 1 |
| DC-link voltage | 16-30 | 16300 | uint16 | 1 |
| Heatsink temp | 16-34 | 16340 | uint16 | 1 |
| Alarm word | 16-90 | 16900 | uint32 | - |
| Warning word | 16-92 | 16920 | uint32 | - |

Holding-register numbering differs by one between some tools and manuals. If the
drive answers with an illegal-data-address exception, probe `address - 1` with
`edge/tools/modbus_probe.py --minus-one` and record the verified value. Always
compare the decoded value with the drive's LCP display before trusting a scale.

Drive serial settings used by the config: P8-30 = Modbus RTU, P8-31 = 1,
P8-32 = 9600, P8-33 = Even, P8-34 = 1. Terminate the bus with 120 ohm at both
ends and connect COM (terminal 61).

## API

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/health` | Liveness and database backend |
| GET | `/api/v1/config` | Signal catalogue, units, limits, display order |
| POST | `/api/v1/ingest/telemetry` | Gateway upload; `X-Gateway-Token` required whenever a token is configured |
| GET | `/api/v1/drives` | Fleet summary with health score and stale flag |
| GET | `/api/v1/drives/{id}/latest` | Latest quality-checked values |
| GET | `/api/v1/drives/{id}/trends?metrics=...&hours=...` | Downsampled history |
| GET | `/api/v1/drives/{id}/events` | Incident timeline |
| POST | `/api/v1/events/{id}/acknowledgement` | Record technician acknowledgement |
| GET | `/api/v1/events/{id}/audit` | Acknowledgement audit trail |
| GET | `/api/v1/drives/{id}/prediction` | Condition indicator and recommendation |
| GET | `/api/v1/system/gateways` | Gateway last-seen status |
| GET | `/api/v1/system/retention` | Row count and oldest/newest sample |
| POST | `/api/v1/system/prune` | Manual retention run (token-protected) |
| POST | `/api/v1/demo/tick` | Insert one simulated sample per demo drive |

Ingestion is idempotent on `message_id`. A retried upload returns
`{"accepted": false, "duplicate": true}` without creating a second row.

## Storage model and sizing

One wide row is stored per upload, not one row per metric. At a 5 s interval that
is 17,280 rows/day per drive. A row with its indexes is roughly 350-500 bytes in
Postgres, so expect about 6-9 MB/day per drive. On the Supabase free 500 MB
allowance, one drive lasts roughly two months without pruning; two or three
drives need a shorter retention window. `RETENTION_DAYS=30` keeps one drive near
180-270 MB; use 14 days if you monitor several drives. Deleted rows are reclaimed
by autovacuum, so disk usage lags the prune slightly.

The gateway keeps every message in a local SQLite outbox before uploading, so a
network outage does not lose data (bounded by `max_outbox_rows`). Replayed
messages keep their original `observed_at`.

## What is real, what is prototype

| Item | Status |
| --- | --- |
| Modbus RTU read path and outbox/retry | Implemented, needs bench verification against the drive |
| DS18B20 housing temperature | Implemented |
| MPU6050 RMS / crest / band-limited velocity | Implemented; trend indicator only, **not** bearing-fault diagnosis |
| Cloud storage, dedupe, retention, events, audit | Implemented |
| Dashboard, stale detection, SIM labels | Implemented |
| Health score and thresholds | Prototype values; replace with approved limits after a baseline capture |
| Authentication | Shared gateway token + optional dashboard Basic auth |
| Notifications | Optional Telegram / webhook |

## Safety and limitations

- This is a monitoring prototype, not a safety function and not a substitute for
  the drive's built-in protection.
- The MPU6050 is a consumer MEMS accelerometer. With a 1 kHz target and 184 Hz
  DLPF, the usable band is about 10-250 Hz. It can trend imbalance, misalignment
  and looseness at 1x/2x/3x running speed; it cannot resolve bearing fault
  frequencies (typically 1-10 kHz).
- A DS18B20 glued or clamped to the motor housing measures housing temperature,
  not winding temperature. Interpret it as a trend, not an absolute thermal limit.
- Cloud alerts depend on the network and on Render being awake; do not rely on
  them for protection. Use the drive's own digital output / relay for trips.
- Prototype thresholds in `rules.py` and `edge/config.example.json` must be
  replaced with values agreed for the actual motor and installation.

## Cleanup

The smoke test creates a drive named `FC301-SMOKE-01`. Remove it when finished:

```sql
DELETE FROM telemetry WHERE drive_id = 'FC301-SMOKE-01';
DELETE FROM events WHERE drive_id = 'FC301-SMOKE-01';
```
