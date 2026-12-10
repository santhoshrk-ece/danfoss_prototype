"""DriveWatch - centralized cloud monitoring for Danfoss drives.

Read-only prototype. The HTTP ingestion endpoint is the cloud boundary; the
Raspberry Pi gateway authenticates with a shared token and posts normalised
telemetry over HTTPS. Storage is Supabase/Postgres in deployment and SQLite for
a laptop demo - both use the same queries through ``db.py``.

No endpoint in this service can command, start, stop or reset a drive.
"""

from __future__ import annotations

import base64
import json
import math
import os
import random
import secrets
import statistics
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from dotenv import load_dotenv

load_dotenv()

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

import notify
import rules
from db import Database, to_iso, utc_now
from signals import DISPLAY_ORDER, LABELS, SIGNALS, is_numeric

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
APP_VERSION = "1.0.0"

DB = Database()
STALE_AFTER_SECONDS = max(5, int(os.getenv("STALE_AFTER_SECONDS", "60")))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "30"))
DEMO_SEED = os.getenv("DEMO_SEED", "true").lower() in {"1", "true", "yes", "on"}
GATEWAY_INGEST_TOKEN = os.getenv("GATEWAY_INGEST_TOKEN", "").strip()
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "").strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
NOTIFY_SIMULATED = os.getenv("NOTIFY_SIMULATED", "false").lower() in {"1", "true", "yes", "on"}

DEMO_DRIVES = {
    "FC301-BENCH-01": {"site": "Bench Lab", "gateway": "pi4-bench-01", "mode": "simulated", "profile": "healthy"},
    "FC301-PUMP-SIM-02": {"site": "Demo Site", "gateway": "sim-gateway-01", "mode": "simulated", "profile": "watch"},
    "FC301-FAN-SIM-03": {"site": "Demo Site", "gateway": "sim-gateway-01", "mode": "simulated", "profile": "risk"},
}

QUALITY_RANK = {"GOOD": 0, "SUSPECT": 1, "BAD": 2}


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class Metric(BaseModel):
    value: float | str
    quality: Literal["GOOD", "SUSPECT", "BAD"] = "GOOD"
    unit: str | None = None


class TelemetryIn(BaseModel):
    message_id: str = Field(min_length=8, max_length=120)
    observed_at: datetime
    tenant_id: str = "danfoss-demo"
    site_id: str = Field(min_length=1, max_length=80)
    drive_id: str = Field(min_length=1, max_length=80)
    gateway_id: str = Field(min_length=1, max_length=80)
    source: Literal["physical", "simulated"] = "physical"
    sequence: int | None = None
    edge_status: Literal["ok", "warning", "critical"] = "ok"
    edge_alarm: str | None = None
    measurements: dict[str, Metric] = Field(min_length=1)

    @field_validator("observed_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class AckIn(BaseModel):
    actor: str = Field(min_length=2, max_length=80)
    note: str = Field(min_length=2, max_length=1000)


# --------------------------------------------------------------------------- #
# Mapping helpers
# --------------------------------------------------------------------------- #
def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _worst_quality(metrics: dict[str, Metric]) -> str:
    worst = "GOOD"
    for metric in metrics.values():
        if QUALITY_RANK[metric.quality] > QUALITY_RANK[worst]:
            worst = metric.quality
    return worst


def _row_values(payload: TelemetryIn) -> dict[str, Any]:
    values: dict[str, Any] = {spec["column"]: None for spec in SIGNALS.values()}
    extra: dict[str, Any] = {}
    for name, metric in payload.measurements.items():
        spec = SIGNALS.get(name)
        if spec is None:
            extra[name] = {"value": metric.value, "unit": metric.unit, "quality": metric.quality}
        elif spec["kind"] == "num":
            number = _num(metric.value)
            if number is not None and spec.get("integer"):
                number = int(round(number))
            values[spec["column"]] = number
        else:
            values[spec["column"]] = str(metric.value)
    if extra:
        values["extra"] = extra
    return values


TELEMETRY_COLUMNS = [
    "message_id",
    "observed_at",
    "ingested_at",
    "tenant_id",
    "site_id",
    "drive_id",
    "gateway_id",
    "source",
    "quality",
    "edge_status",
    "msg_sequence",
    *[spec["column"] for spec in SIGNALS.values()],
    "extra",
]

INSERT_TELEMETRY = (
    f"INSERT INTO telemetry ({', '.join(TELEMETRY_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in TELEMETRY_COLUMNS)}) "
    "ON CONFLICT (message_id) DO NOTHING"
)


def _metrics_from_row(row: Any) -> dict[str, dict[str, Any]]:
    row = dict(row)
    observed = to_iso(row.get("observed_at"))
    quality = row.get("quality", "GOOD")
    metrics: dict[str, dict[str, Any]] = {}
    for name, spec in SIGNALS.items():
        value = row.get(spec["column"])
        if value is None:
            continue
        metrics[name] = {
            "value": value,
            "unit": spec["unit"],
            "quality": quality,
            "observed_at": observed,
            "label": LABELS.get(name, name),
        }
    raw_extra = row.get("extra")
    if isinstance(raw_extra, str) and raw_extra.strip():
        try:
            raw_extra = json.loads(raw_extra)
        except json.JSONDecodeError:
            raw_extra = None
    if isinstance(raw_extra, dict):
        for name, payload in raw_extra.items():
            if not isinstance(payload, dict):
                continue
            metrics[name] = {
                "value": payload.get("value"),
                "unit": payload.get("unit"),
                "quality": payload.get("quality", "GOOD"),
                "observed_at": observed,
                "label": payload.get("label", name),
            }
    return metrics


# --------------------------------------------------------------------------- #
# Events, rules, scoring
# --------------------------------------------------------------------------- #
def insert_event(
    conn: Any,
    *,
    drive_id: str,
    occurred_at: datetime,
    event_type: str,
    severity: str,
    title: str,
    detail: str,
    rule_id: str,
    value: float | None,
    threshold: float | None,
    source: str,
) -> dict[str, Any] | None:
    """Open an incident unless the same rule is already active for this drive."""
    active = conn.execute(
        "SELECT id FROM events WHERE drive_id=? AND rule_id=? AND state IN ('NEW','ACKNOWLEDGED') LIMIT 1",
        (drive_id, rule_id),
    ).fetchone()
    if active:
        return None

    event_id = str(uuid.uuid4())
    occurred = to_iso(occurred_at)
    conn.execute(
        """INSERT INTO events
           (id, drive_id, occurred_at, event_type, severity, state, title, detail,
            rule_id, value_num, threshold_num, source, acknowledged_by,
            acknowledgement_note, acknowledged_at)
           VALUES (?, ?, ?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)""",
        (event_id, drive_id, occurred, event_type, severity, title, detail, rule_id, value, threshold, source),
    )
    return {
        "id": event_id,
        "drive_id": drive_id,
        "occurred_at": occurred,
        "event_type": event_type,
        "severity": severity,
        "state": "NEW",
        "title": title,
        "detail": detail,
        "rule_id": rule_id,
        "value_num": value,
        "threshold_num": threshold,
        "source": source,
    }


def _sustained(conn: Any, drive_id: str, column: str, threshold: float, direction: str) -> bool:
    rows = conn.execute(
        f"SELECT {column} AS value FROM telemetry WHERE drive_id=? AND {column} IS NOT NULL "
        "ORDER BY observed_at DESC LIMIT ?",
        (drive_id, rules.PERSISTENCE_SAMPLES),
    ).fetchall()
    values = [row["value"] for row in rows]
    if len(values) < rules.PERSISTENCE_SAMPLES:
        return False
    if direction == "high":
        return all(value >= threshold for value in values)
    return all(value <= threshold for value in values)


def evaluate_payload(conn: Any, payload: TelemetryIn) -> list[dict[str, Any]]:
    """Create incidents for sustained limit breaches and drive alarm words."""
    created: list[dict[str, Any]] = []
    source = "edge" if payload.source == "physical" else "simulation"
    samples = {
        name: {"value": metric.value, "quality": metric.quality}
        for name, metric in payload.measurements.items()
    }

    for candidate in rules.evaluate(samples):
        column = SIGNALS[candidate["metric"]]["column"]
        if not _sustained(conn, payload.drive_id, column, candidate["threshold"], candidate["direction"]):
            continue
        event = insert_event(
            conn,
            drive_id=payload.drive_id,
            occurred_at=payload.observed_at,
            event_type="CONDITION_LIMIT",
            severity=candidate["severity"],
            title=candidate["title"],
            detail=candidate["detail"],
            rule_id=candidate["rule_id"],
            value=candidate["value"],
            threshold=candidate["threshold"],
            source=source,
        )
        if event:
            created.append(event)

    for name, rule_id, severity, title in (
        ("alarm_code", "drive_alarm_word", "CRITICAL", "Drive alarm word active"),
        ("warning_code", "drive_warning_word", "WARNING", "Drive warning word active"),
    ):
        sample = payload.measurements.get(name)
        if sample is None or sample.quality != "GOOD":
            continue
        value = _num(sample.value)
        if not value:
            continue
        event = insert_event(
            conn,
            drive_id=payload.drive_id,
            occurred_at=payload.observed_at,
            event_type="DRIVE_ALARM",
            severity=severity,
            title=title,
            detail=(
                f"Danfoss {name.replace('_', ' ')} = 0x{int(value):04X}. "
                "Decode the bits with the drive's programming guide; this prototype does not guess them."
            ),
            rule_id=rule_id,
            value=value,
            threshold=None,
            source=source,
        )
        if event:
            created.append(event)

    return created


def _latest_row(conn: Any, drive_id: str) -> Any:
    return conn.execute(
        "SELECT * FROM telemetry WHERE drive_id=? ORDER BY observed_at DESC LIMIT 1",
        (drive_id,),
    ).fetchone()


def _asset_exists(conn: Any, drive_id: str) -> bool:
    return conn.execute("SELECT 1 FROM telemetry WHERE drive_id=? LIMIT 1", (drive_id,)).fetchone() is not None


def _age_seconds(last_seen: str | None) -> float | None:
    if not last_seen:
        return None
    parsed = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
    return max(0.0, (utc_now() - parsed).total_seconds())


def confidence_and_score(conn: Any, drive_id: str, metrics: dict[str, dict], last_seen: str | None) -> dict:
    if not last_seen:
        return {"health_score": None, "condition": "INSUFFICIENT DATA", "confidence": 0, "contributors": []}

    now = utc_now()
    quality_row = conn.execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN quality='GOOD' THEN 1 ELSE 0 END) AS good "
        "FROM telemetry WHERE drive_id=? AND observed_at>=?",
        (drive_id, now - timedelta(hours=24)),
    ).fetchone()
    total = (quality_row["total"] or 0) if quality_row else 0
    good = (quality_row["good"] or 0) if quality_row else 0
    confidence = good / total if total else 0.0

    contributors: list[dict[str, Any]] = []
    component_risks = {"temperature": 0.0, "vibration": 0.0, "electrical": 0.0, "power": 0.0, "alarms": 0.0}
    feature_specs = [
        ("motor_temperature_c", "temperature", "Motor temperature"),
        ("heatsink_temp_c", "temperature", "Heatsink temperature"),
        ("vibration_rms_mm_s", "vibration", "Vibration RMS"),
        ("vibration_rms_g", "vibration", "Vibration acceleration"),
        ("output_current_a", "electrical", "Output current"),
        ("power_factor", "power", "Power factor"),
    ]
    seven_days = now - timedelta(days=7)

    for metric, bucket, label in feature_specs:
        current = metrics.get(metric, {}).get("value")
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            continue
        column = SIGNALS[metric]["column"]
        history = conn.execute(
            f"SELECT {column} AS value FROM telemetry WHERE drive_id=? AND quality='GOOD' "
            f"AND observed_at>=? AND {column} IS NOT NULL ORDER BY observed_at DESC LIMIT 500",
            (drive_id, seven_days),
        ).fetchall()
        values = [float(row["value"]) for row in history if row["value"] is not None]
        if len(values) < 10:
            continue
        baseline = statistics.median(values)
        mad = statistics.median([abs(value - baseline) for value in values]) or 0.1
        z = abs(0.6745 * (float(current) - baseline) / mad)
        local_risk = min(100.0, max(0.0, (z - 1.2) * 24))
        component_risks[bucket] = max(component_risks[bucket], local_risk)
        if local_risk >= 8:
            contributors.append(
                {
                    "feature": metric,
                    "label": label,
                    "effect": round(local_risk),
                    "detail": f"{z:.1f} robust deviations from the recent baseline",
                }
            )

    recent_events = conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE drive_id=? AND occurred_at>=? AND state IN ('NEW','ACKNOWLEDGED')",
        (drive_id, seven_days),
    ).fetchone()["n"] or 0
    component_risks["alarms"] = min(100.0, recent_events * 22)
    if recent_events:
        contributors.append(
            {
                "feature": "alarm_recurrence",
                "label": "Active condition events",
                "effect": round(component_risks["alarms"]),
                "detail": f"{recent_events} active condition event(s) in the last seven days",
            }
        )

    risk = (
        0.30 * component_risks["temperature"]
        + 0.30 * component_risks["vibration"]
        + 0.20 * component_risks["electrical"]
        + 0.10 * component_risks["power"]
        + 0.10 * component_risks["alarms"]
    )
    if confidence < 0.8:
        return {
            "health_score": None,
            "condition": "INSUFFICIENT DATA",
            "confidence": round(confidence, 2),
            "contributors": sorted(contributors, key=lambda c: c["effect"], reverse=True)[:4],
        }
    health = round(max(0.0, 100.0 - risk))
    condition = "NORMAL" if health >= 80 else "WATCH" if health >= 60 else "WARNING" if health >= 40 else "CRITICAL"
    return {
        "health_score": health,
        "condition": condition,
        "confidence": round(confidence, 2),
        "contributors": sorted(contributors, key=lambda c: c["effect"], reverse=True)[:4],
    }


# --------------------------------------------------------------------------- #
# Ingestion and retention
# --------------------------------------------------------------------------- #
def ingest(payload: TelemetryIn) -> tuple[bool, list[dict[str, Any]]]:
    """Store one message atomically. Returns (accepted, created_events)."""
    values = _row_values(payload)
    row = [
        payload.message_id,
        payload.observed_at,
        utc_now(),
        payload.tenant_id,
        payload.site_id,
        payload.drive_id,
        payload.gateway_id,
        payload.source,
        _worst_quality(payload.measurements),
        payload.edge_status,
        payload.sequence,
        *[values[spec["column"]] for spec in SIGNALS.values()],
        values.get("extra"),
    ]
    with DB.connect() as conn:
        cursor = conn.execute(INSERT_TELEMETRY, row)
        if (cursor.rowcount or 0) <= 0:
            return False, []
        created = evaluate_payload(conn, payload)
    _maybe_prune()
    return True, created


_last_prune = 0.0


def _maybe_prune(force: bool = False) -> None:
    global _last_prune
    if RETENTION_DAYS <= 0:
        return
    import time

    if not force and time.time() - _last_prune < 3600:
        return
    _last_prune = time.time()
    cutoff = utc_now() - timedelta(days=RETENTION_DAYS)
    try:
        with DB.connect() as conn:
            conn.execute("DELETE FROM telemetry WHERE observed_at < ?", (cutoff,))
    except Exception:  # never fail ingestion because housekeeping failed
        pass


def _record_notifications(records: list[dict[str, Any]]) -> None:
    if not records:
        return
    with DB.connect() as conn:
        for record in records:
            conn.execute(
                "INSERT INTO notification_log (id, created_at, channel, subject, ok, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    utc_now(),
                    record["channel"],
                    record["subject"],
                    1 if record["ok"] else 0,
                    record["detail"],
                ),
            )


def notify_events(events: list[dict[str, Any]]) -> None:
    if not events:
        return
    if any(event.get("source") == "simulation" for event in events) and not NOTIFY_SIMULATED:
        return
    records = notify.deliver(events)
    _record_notifications(records)


# --------------------------------------------------------------------------- #
# Demo data
# --------------------------------------------------------------------------- #
def sample_payload(drive_id: str, at: datetime) -> TelemetryIn:
    cfg = DEMO_DRIVES[drive_id]
    elapsed_minutes = (at - utc_now()).total_seconds() / 60
    phase = math.sin(elapsed_minutes / 40 + len(drive_id))
    profile = cfg["profile"]
    frequency = 44 + phase * 5 + random.uniform(-0.6, 0.6)
    current = 8.2 + phase * 0.8 + random.uniform(-0.25, 0.25)
    motor_c = 64 + phase * 1.8 + random.uniform(-0.6, 0.6)
    vibration_mm_s = 2.0 + abs(phase) * 0.3 + random.uniform(-0.08, 0.08)
    power_factor = 0.92 + random.uniform(-0.015, 0.015)

    if profile == "watch":
        motor_c += 5 + max(0, elapsed_minutes + 120) * 0.004
        vibration_mm_s += 0.9 + max(0, elapsed_minutes + 90) * 0.003
    elif profile == "risk":
        motor_c += 12 + max(0, elapsed_minutes + 180) * 0.012
        vibration_mm_s += 2.2 + max(0, elapsed_minutes + 120) * 0.012
        current += 1.4

    return TelemetryIn(
        message_id=str(uuid.uuid4()),
        observed_at=at,
        site_id=cfg["site"].lower().replace(" ", "-"),
        drive_id=drive_id,
        gateway_id=cfg["gateway"],
        source=cfg["mode"],
        sequence=None,
        edge_status="ok",
        measurements={
            "run_state": Metric(value="RUNNING", unit="state"),
            "output_frequency_hz": Metric(value=round(frequency, 2), unit="Hz"),
            "output_current_a": Metric(value=round(current, 2), unit="A"),
            "output_voltage_v": Metric(value=round(398 + random.uniform(-3, 3), 1), unit="V"),
            "power_kw": Metric(value=round(current * 0.55, 2), unit="kW"),
            "power_factor": Metric(value=round(power_factor, 3), unit="ratio"),
            "dc_link_voltage_v": Metric(value=round(562 + random.uniform(-4, 4), 1), unit="V"),
            "speed_rpm": Metric(value=round(frequency * 60 / 2, 0), unit="rpm"),
            "heatsink_temp_c": Metric(value=round(48 + phase * 2 + random.uniform(-0.5, 0.5), 1), unit="degC"),
            "motor_temperature_c": Metric(value=round(motor_c, 2), unit="degC"),
            "vibration_rms_mm_s": Metric(value=round(max(vibration_mm_s, 0.1), 2), unit="mm/s"),
            "vibration_rms_g": Metric(value=round(max(vibration_mm_s, 0.1) / 314.0, 4), unit="g"),
            "vibration_crest_factor": Metric(value=round(3.0 + random.uniform(-0.2, 0.4), 2), unit="ratio"),
            "vibration_dominant_hz": Metric(value=round(frequency, 1), unit="Hz"),
        },
    )


def seed_demo_data() -> None:
    if not DEMO_SEED:
        return
    with DB.connect() as conn:
        if conn.execute("SELECT 1 FROM telemetry LIMIT 1").fetchone():
            return

    end = utc_now().replace(second=0, microsecond=0)
    rows = []
    for minutes in range(12 * 60, -1, -15):
        point = end - timedelta(minutes=minutes)
        for drive_id in DEMO_DRIVES:
            payload = sample_payload(drive_id, point)
            values = _row_values(payload)
            rows.append(
                [
                    payload.message_id,
                    payload.observed_at,
                    utc_now(),
                    payload.tenant_id,
                    payload.site_id,
                    payload.drive_id,
                    payload.gateway_id,
                    payload.source,
                    _worst_quality(payload.measurements),
                    payload.edge_status,
                    payload.sequence,
                    *[values[spec["column"]] for spec in SIGNALS.values()],
                    values.get("extra"),
                ]
            )
    if not rows:
        return
    with DB.connect() as conn:
        conn.executemany(INSERT_TELEMETRY, rows)
        # A short, clearly labelled incident history so the demo dashboard is not empty.
        if conn.execute("SELECT 1 FROM events LIMIT 1").fetchone() is None:
            insert_event(
                conn,
                drive_id="FC301-FAN-SIM-03",
                occurred_at=end - timedelta(hours=3),
                event_type="CONDITION_LIMIT",
                severity="WARNING",
                title="Vibration velocity (RMS) above limit",
                detail="Seeded demo history: vibration above the prototype warning band for a sustained period.",
                rule_id="vibration_rms_mm_s_high_warning_sustained",
                value=5.4,
                threshold=4.5,
                source="simulation",
            )
            insert_event(
                conn,
                drive_id="FC301-PUMP-SIM-02",
                occurred_at=end - timedelta(hours=1),
                event_type="CONDITION_LIMIT",
                severity="WARNING",
                title="Motor housing temperature above limit",
                detail="Seeded demo history: housing temperature above the prototype warning band.",
                rule_id="motor_temperature_c_high_warning_sustained",
                value=81.2,
                threshold=80.0,
                source="simulation",
            )


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    DB.init_schema()
    seed_demo_data()
    _maybe_prune(force=True)
    yield


app = FastAPI(title="DriveWatch - Danfoss Drive Monitor", version=APP_VERSION, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

OPEN_PATHS = {"/api/health", "/api/v1/ingest/telemetry"}


def _basic_authorised(header: str | None) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8")
    except Exception:
        return False
    user, _, password = decoded.partition(":")
    return secrets.compare_digest(user, DASHBOARD_USER) and secrets.compare_digest(password, DASHBOARD_PASSWORD)


@app.middleware("http")
async def dashboard_auth(request: Request, call_next):
    if DASHBOARD_USER and DASHBOARD_PASSWORD and request.url.path not in OPEN_PATHS:
        if not _basic_authorised(request.headers.get("authorization")):
            return Response(
                status_code=401,
                content="Authentication required",
                headers={"WWW-Authenticate": 'Basic realm="DriveWatch"'},
            )
    return await call_next(request)


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "danfoss-drive-monitor",
        "version": APP_VERSION,
        "database": DB.backend,
        "time": to_iso(utc_now()),
        "demo_seed": DEMO_SEED,
        "notifications": notify.configured(),
    }


@app.get("/api/v1/config")
def config() -> dict:
    """Signal catalogue so the dashboard never hard-codes units or limits."""
    return {
        "stale_after_seconds": STALE_AFTER_SECONDS,
        "retention_days": RETENTION_DAYS,
        "signals": {
            name: {"unit": spec["unit"], "label": LABELS.get(name, name), "numeric": spec["kind"] == "num"}
            for name, spec in SIGNALS.items()
        },
        "display_order": DISPLAY_ORDER,
        "limits": rules.LIMITS,
        "persistence_samples": rules.PERSISTENCE_SAMPLES,
        "demo_drives": sorted(DEMO_DRIVES),
    }


@app.post("/api/v1/ingest/telemetry", status_code=202)
def ingest_telemetry(
    payload: TelemetryIn,
    background: BackgroundTasks,
    x_gateway_token: str | None = Header(default=None),
) -> dict:
    # Any ingestion is a write. When a gateway token is configured, require it for
    # simulated uploads too so a public URL cannot be used to fill the database.
    if GATEWAY_INGEST_TOKEN:
        if not x_gateway_token or not secrets.compare_digest(x_gateway_token, GATEWAY_INGEST_TOKEN):
            raise HTTPException(401, "Invalid gateway credential")
    elif payload.source == "physical":
        raise HTTPException(503, "Physical gateway ingestion is not configured on this server")

    accepted, created = ingest(payload)
    if created:
        background.add_task(notify_events, created)
    return {
        "accepted": accepted,
        "message_id": payload.message_id,
        "duplicate": not accepted,
        "events_created": len(created),
    }


@app.post("/api/v1/demo/tick")
def demo_tick() -> dict:
    stamped = utc_now()
    created_total = 0
    for drive_id in DEMO_DRIVES:
        _, created = ingest(sample_payload(drive_id, stamped))
        created_total += len(created)
    return {"created_at": to_iso(stamped), "mode": "SIMULATED/DEMO", "events_created": created_total}


@app.get("/api/v1/drives")
def drives() -> list[dict]:
    result: list[dict[str, Any]] = []
    with DB.connect() as conn:
        rows = conn.execute(
            """SELECT t.* FROM telemetry t
               JOIN (SELECT drive_id, MAX(observed_at) AS latest FROM telemetry GROUP BY drive_id) x
                 ON t.drive_id = x.drive_id AND t.observed_at = x.latest
               ORDER BY t.drive_id"""
        ).fetchall()
        active = {
            row["drive_id"]: row["n"]
            for row in conn.execute(
                "SELECT drive_id, COUNT(*) AS n FROM events WHERE state IN ('NEW','ACKNOWLEDGED') GROUP BY drive_id"
            ).fetchall()
        }
        seen: set[str] = set()
        for raw in rows:
            row = dict(raw)
            if row["drive_id"] in seen:
                continue
            seen.add(row["drive_id"])
            metrics = _metrics_from_row(row)
            last_seen = to_iso(row["observed_at"])
            age = _age_seconds(last_seen)
            score = confidence_and_score(conn, row["drive_id"], metrics, last_seen)
            result.append(
                {
                    "drive_id": row["drive_id"],
                    "site": row["site_id"],
                    "gateway_id": row["gateway_id"],
                    "source": row["source"],
                    "sequence": row.get("msg_sequence"),
                    "edge_status": row.get("edge_status", "ok"),
                    "last_seen": last_seen,
                    "age_seconds": round(age) if age is not None else None,
                    "stale": age is not None and age > STALE_AFTER_SECONDS,
                    "active_events": active.get(row["drive_id"], 0),
                    "metrics": metrics,
                    **score,
                }
            )
    return result


@app.get("/api/v1/drives/{drive_id}/latest")
def drive_latest(drive_id: str) -> dict:
    with DB.connect() as conn:
        row = _latest_row(conn, drive_id)
        if row is None:
            raise HTTPException(404, "Unknown drive")
        row = dict(row)
        metrics = _metrics_from_row(row)
        last_seen = to_iso(row["observed_at"])
        score = confidence_and_score(conn, drive_id, metrics, last_seen)
    age = _age_seconds(last_seen)
    return {
        "drive_id": drive_id,
        "site": row["site_id"],
        "gateway_id": row["gateway_id"],
        "source": row["source"],
        "edge_status": row.get("edge_status", "ok"),
        "last_seen": last_seen,
        "age_seconds": round(age) if age is not None else None,
        "stale": age is not None and age > STALE_AFTER_SECONDS,
        "metrics": metrics,
        **score,
    }


@app.get("/api/v1/drives/{drive_id}/trends")
def trends(
    drive_id: str,
    metrics: Annotated[str, Query(description="Comma-separated signal names")] = (
        "motor_temperature_c,vibration_rms_mm_s,output_frequency_hz"
    ),
    hours: Annotated[int, Query(ge=1, le=720)] = 24,
) -> dict:
    wanted = [name.strip() for name in metrics.split(",") if name.strip()]
    unknown = [name for name in wanted if name not in SIGNALS]
    non_numeric = [name for name in wanted if name in SIGNALS and not is_numeric(name)]
    if unknown:
        raise HTTPException(400, f"Unknown metrics: {', '.join(unknown)}")
    if non_numeric:
        raise HTTPException(400, f"Non-numeric metrics: {', '.join(non_numeric)}")
    if not wanted:
        raise HTTPException(400, "At least one metric is required")

    cutoff = utc_now() - timedelta(hours=hours)
    projection = ", ".join(f"{SIGNALS[name]['column']} AS \"{name}\"" for name in wanted)
    with DB.connect() as conn:
        if not _asset_exists(conn, drive_id):
            raise HTTPException(404, "Unknown drive")
        rows = conn.execute(
            f"SELECT observed_at, {projection} FROM telemetry WHERE drive_id=? AND observed_at>=? ORDER BY observed_at",
            (drive_id, cutoff),
        ).fetchall()

    series: dict[str, list[dict[str, Any]]] = {name: [] for name in wanted}
    for row in rows:
        for name in wanted:
            value = row[name]
            if value is None:
                continue
            series[name].append({"at": to_iso(row["observed_at"]), "value": value})
    return {
        "drive_id": drive_id,
        "hours": hours,
        "series": {name: _downsample(points) for name, points in series.items()},
    }


def _downsample(points: list[dict[str, Any]], max_points: int = 800) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    bucket = math.ceil(len(points) / max_points)
    reduced = []
    for index in range(0, len(points), bucket):
        chunk = points[index : index + bucket]
        reduced.append(
            {
                "at": chunk[len(chunk) // 2]["at"],
                "value": round(statistics.fmean(point["value"] for point in chunk), 4),
            }
        )
    return reduced


@app.get("/api/v1/drives/{drive_id}/events")
def drive_events(drive_id: str, limit: Annotated[int, Query(ge=1, le=200)] = 25) -> list[dict]:
    with DB.connect() as conn:
        if not _asset_exists(conn, drive_id):
            raise HTTPException(404, "Unknown drive")
        rows = conn.execute(
            "SELECT * FROM events WHERE drive_id=? ORDER BY occurred_at DESC LIMIT ?",
            (drive_id, limit),
        ).fetchall()
    return [_event_out(row) for row in rows]


@app.post("/api/v1/events/{event_id}/acknowledgement")
def acknowledge(event_id: str, ack: AckIn) -> dict:
    with DB.connect() as conn:
        event = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if not event:
            raise HTTPException(404, "Unknown event")
        if event["state"] == "CLOSED":
            raise HTTPException(409, "Closed event cannot be acknowledged")
        timestamp = utc_now()
        conn.execute(
            "UPDATE events SET state='ACKNOWLEDGED', acknowledged_by=?, acknowledgement_note=?, acknowledged_at=? WHERE id=?",
            (ack.actor, ack.note, timestamp, event_id),
        )
        conn.execute(
            "INSERT INTO audit_log (id, created_at, actor, action, subject_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), timestamp, ack.actor, "ACKNOWLEDGE_EVENT", event_id, ack.note),
        )
    return {"event_id": event_id, "state": "ACKNOWLEDGED"}


@app.get("/api/v1/events/{event_id}/audit")
def event_audit(event_id: str) -> list[dict]:
    with DB.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE subject_id=? ORDER BY created_at DESC", (event_id,)
        ).fetchall()
    return [
        {**dict(row), "created_at": to_iso(row["created_at"])}
        for row in rows
    ]


def _event_out(row: Any) -> dict:
    data = dict(row)
    for key in ("occurred_at", "acknowledged_at"):
        if key in data:
            data[key] = to_iso(data[key])
    return data


@app.get("/api/v1/drives/{drive_id}/prediction")
def prediction(drive_id: str) -> dict:
    with DB.connect() as conn:
        row = _latest_row(conn, drive_id)
        if row is None:
            raise HTTPException(404, "Unknown drive")
        metrics = _metrics_from_row(row)
        score = confidence_and_score(conn, drive_id, metrics, to_iso(row["observed_at"]))
    recommendation = {
        "NORMAL": "Continue monitoring against the approved baseline.",
        "WATCH": "Review at the next planned maintenance opportunity.",
        "WARNING": "Investigate the listed contributors and check for recurring conditions.",
        "CRITICAL": "Escalate to the responsible technician for prompt assessment.",
        "INSUFFICIENT DATA": "Restore data quality or collect a longer reviewed baseline before scoring.",
    }[score["condition"]]
    return {
        "drive_id": drive_id,
        "scored_at": to_iso(utc_now()),
        **score,
        "recommendation": recommendation,
        "model_version": "robust-baseline-1.0",
        "disclaimer": "Condition risk indicator only - not a validated failure prediction or safety function.",
    }


@app.get("/api/v1/system/gateways")
def gateways() -> list[dict]:
    with DB.connect() as conn:
        rows = conn.execute(
            "SELECT gateway_id, MAX(observed_at) AS last_seen, COUNT(DISTINCT drive_id) AS drives, "
            "MAX(source) AS source FROM telemetry GROUP BY gateway_id"
        ).fetchall()
    output = []
    for row in rows:
        last_seen = to_iso(row["last_seen"])
        age = _age_seconds(last_seen)
        output.append(
            {
                "gateway_id": row["gateway_id"],
                "last_seen": last_seen,
                "age_seconds": round(age) if age is not None else None,
                "drives": row["drives"],
                "source": row["source"],
                "status": "ONLINE" if age is not None and age <= STALE_AFTER_SECONDS else "STALE",
            }
        )
    return output


@app.get("/api/v1/system/retention")
def retention() -> dict:
    with DB.connect() as conn:
        summary = conn.execute(
            "SELECT COUNT(*) AS rows, MIN(observed_at) AS oldest, MAX(observed_at) AS newest FROM telemetry"
        ).fetchone()
    return {
        "retention_days": RETENTION_DAYS,
        "rows": summary["rows"],
        "oldest": to_iso(summary["oldest"]),
        "newest": to_iso(summary["newest"]),
        "database": DB.backend,
    }


@app.post("/api/v1/system/prune")
def prune(x_gateway_token: str | None = Header(default=None)) -> dict:
    """Manual retention run. Protected by the gateway token when one is configured."""
    if GATEWAY_INGEST_TOKEN and (not x_gateway_token or not secrets.compare_digest(x_gateway_token, GATEWAY_INGEST_TOKEN)):
        raise HTTPException(401, "Invalid gateway credential")
    before = None
    with DB.connect() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM telemetry").fetchone()["n"]
    _maybe_prune(force=True)
    with DB.connect() as conn:
        after = conn.execute("SELECT COUNT(*) AS n FROM telemetry").fetchone()["n"]
    return {"deleted": (before or 0) - (after or 0), "retention_days": RETENTION_DAYS}
