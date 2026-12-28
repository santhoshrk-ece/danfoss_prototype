#!/usr/bin/env python3
"""Read-only Danfoss FC 301/302 Raspberry Pi edge gateway.

Cycle:
  1. Poll approved Modbus RTU holding registers when a modbus block is configured
     (read-only; sensors-only mode works without one).
  2. Read a DS18B20 motor housing temperature.
  3. Read vibration features written by sensors/mpu6050_features.py.
  4. Validate, attach drive/site/gateway identity and an original timestamp.
  5. Apply local threshold rules (edge status) for immediate local indication.
  6. Persist the message in a local SQLite outbox, then upload over HTTPS.
  7. On failure, keep the queue and replay it in order with original timestamps.

There is no Modbus write call and no drive-control path in this file.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import signal
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

try:
    from pymodbus.client import ModbusSerialClient
except ImportError:  # simulation mode is usable before pymodbus is installed
    ModbusSerialClient = None

LOG = logging.getLogger("drivewatch-gateway")
RUNNING = True

# Fields the vibration daemon may publish, with their units.
CONDITION_FIELDS = {
    "vibration_rms_g": "g",
    "vibration_rms_mm_s": "mm/s",
    "vibration_crest_factor": "ratio",
    "vibration_dominant_hz": "Hz",
    "vibration_sample_rate_hz": "Hz",
    "vibration_samples": "count",
    "vibration_window_s": "s",
}

# Local, immediate indication only. The cloud keeps its own reviewed rules.
DEFAULT_LOCAL_LIMITS = {
    "motor_temperature_c": {"warn": 80.0, "critical": 90.0},
    "heatsink_temp_c": {"warn": 80.0, "critical": 90.0},
    "vibration_rms_mm_s": {"warn": 4.5, "critical": 7.1},
    "vibration_rms_g": {"warn": 0.10, "critical": 0.20},
    "output_current_a": {"warn": 11.0, "critical": 12.0},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Outbox
# --------------------------------------------------------------------------- #
class Outbox:
    def __init__(self, path: str, max_rows: int = 200_000) -> None:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.max_rows = max_rows
        self.conn = sqlite3.connect(destination)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS outgoing (
                   message_id TEXT PRIMARY KEY,
                   created_at TEXT NOT NULL,
                   payload    TEXT NOT NULL,
                   attempts   INTEGER NOT NULL DEFAULT 0
               )"""
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_outgoing_created ON outgoing(created_at)")
        self.conn.commit()

    def add(self, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO outgoing(message_id, created_at, payload) VALUES (?, ?, ?)",
            (payload["message_id"], utc_now(), json.dumps(payload, separators=(",", ":"))),
        )
        self.conn.commit()
        self.trim()

    def trim(self) -> None:
        """Protect the SD card / SSD from an unbounded offline queue."""
        (count,) = self.conn.execute("SELECT COUNT(*) FROM outgoing").fetchone()
        if count > self.max_rows:
            excess = count - self.max_rows
            dropped = self.conn.execute(
                "DELETE FROM outgoing WHERE message_id IN "
                "(SELECT message_id FROM outgoing ORDER BY created_at LIMIT ?)",
                (excess,),
            ).rowcount
            self.conn.commit()
            LOG.error("Outbox full: dropped %s oldest queued message(s). Data older than the cap is lost.", dropped)

    def pending(self, limit: int = 50) -> list[tuple[str, str]]:
        return list(
            self.conn.execute("SELECT message_id, payload FROM outgoing ORDER BY created_at LIMIT ?", (limit,))
        )

    def sent(self, message_id: str) -> None:
        self.conn.execute("DELETE FROM outgoing WHERE message_id=?", (message_id,))
        self.conn.commit()

    def failed_attempt(self, message_id: str) -> int:
        self.conn.execute("UPDATE outgoing SET attempts=attempts+1 WHERE message_id=?", (message_id,))
        self.conn.commit()
        return self.conn.execute("SELECT attempts FROM outgoing WHERE message_id=?", (message_id,)).fetchone()[0]

    def depth(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM outgoing").fetchone()[0]

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- #
# Modbus
# --------------------------------------------------------------------------- #
def _read_holding(client: Any, address: int, count: int, slave: int) -> Any:
    """pymodbus renamed `slave` to `device_id`; support both."""
    try:
        return client.read_holding_registers(address=address, count=count, device_id=slave)
    except TypeError:
        return client.read_holding_registers(address=address, count=count, slave=slave)


def _decode(registers: list[int], spec: dict[str, Any]) -> int:
    kind = str(spec.get("kind", "uint16")).lower()
    if kind in {"uint16", "int16"}:
        raw = registers[0]
    elif kind in {"uint32", "int32"}:
        raw = (registers[0] << 16) | registers[1]
    else:
        raise ValueError(f"Unsupported register kind: {kind}")
    if kind.startswith("int") and raw >= (1 << (16 * (2 if kind.endswith("32") else 1) - 1)):
        raw -= 1 << (16 * (2 if kind.endswith("32") else 1))
    return raw


class ModbusReader:
    def __init__(self, settings: dict[str, Any]) -> None:
        if ModbusSerialClient is None:
            raise RuntimeError("pymodbus is not installed; run: pip install -r edge/requirements.txt")
        self.settings = settings
        self.last_failed = 0
        self.last_total = 0
        self.client = ModbusSerialClient(
            port=settings["port"],
            baudrate=int(settings.get("baudrate", 9600)),
            parity=settings.get("parity", "E"),
            stopbits=int(settings.get("stopbits", 1)),
            bytesize=int(settings.get("bytesize", 8)),
            timeout=float(settings.get("timeout_seconds", 1)),
        )

    def _ensure_connection(self) -> None:
        if not getattr(self.client, "connected", False):
            if not self.client.connect():
                raise ConnectionError(f"Cannot open configured RS-485 port {self.settings['port']}")

    def read(self) -> dict[str, dict[str, Any]]:
        self._ensure_connection()
        slave = int(self.settings.get("slave_id", 1))
        readings: dict[str, dict[str, Any]] = {}

        registers = self.settings.get("registers", {})
        failed = 0
        for name, spec in registers.items():
            address = spec.get("address")
            if not isinstance(address, int) or address < 0:
                raise ValueError(
                    f"Register '{name}' has no verified numeric address. "
                    "Replace SET_FROM_VERIFIED_FC301_DOCUMENTATION with an approved value."
                )
            count = int(spec.get("count", 1))
            result = _read_holding(self.client, address, count, slave)
            if result.isError() or not getattr(result, "registers", None) or len(result.registers) < count:
                # Omit failed readouts instead of writing a bogus 0.0 into wide columns.
                failed += 1
                continue
            raw = _decode(result.registers, spec)
            readings[name] = {
                "value": round(raw * float(spec.get("scale", 1)), 6),
                "unit": spec.get("unit"),
                "quality": "GOOD",
            }

        self.last_total = len(registers)
        self.last_failed = failed
        return readings


# --------------------------------------------------------------------------- #
# Sensors
# --------------------------------------------------------------------------- #
def read_ds18b20(path: str | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    try:
        raw = Path(path).read_text(encoding="ascii")
        if "YES" not in raw or "t=" not in raw:
            raise ValueError("invalid DS18B20 response (CRC check failed)")
        celsius = int(raw.rsplit("t=", 1)[1].strip()) / 1000
        if not -55 <= celsius <= 150:
            raise ValueError(f"implausible DS18B20 value: {celsius}")
        return {"motor_temperature_c": {"value": round(celsius, 2), "unit": "degC", "quality": "GOOD"}}
    except (OSError, ValueError) as exc:
        LOG.warning("Temperature sensor unavailable: %s", exc)
        return {"sensor_status": {"value": "TEMP_SENSOR_MISSING", "unit": None, "quality": "BAD"}}


def read_condition_file(path: str | None, max_age_seconds: float = 15.0) -> dict[str, dict[str, Any]]:
    """Read features written by the vibration daemon. Never invents a waveform."""
    if not path:
        return {}
    target = Path(path)
    try:
        age = time.time() - target.stat().st_mtime
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        LOG.warning("Vibration feature file unavailable: %s", exc)
        return {"sensor_status": {"value": "VIBRATION_SENSOR_MISSING", "unit": None, "quality": "BAD"}}

    if age <= max_age_seconds:
        quality = "GOOD"
    elif age <= max_age_seconds * 4:
        quality = "SUSPECT"
    else:
        quality = "BAD"

    output: dict[str, dict[str, Any]] = {}
    for name, unit in CONDITION_FIELDS.items():
        value = data.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            output[name] = {"value": float(value), "unit": unit, "quality": quality}
    if quality != "GOOD":
        output["sensor_status"] = {
            "value": f"VIBRATION_STALE_{age:.0f}s",
            "unit": None,
            "quality": quality,
        }
    return output


def derive_run_state(measurements: dict[str, dict[str, Any]]) -> str:
    """Derive a display state from readouts, not from guessed status-word bits.

    Alarm/warning words are authoritative when present. The drive's status word
    bit assignments vary by profile/firmware, so this function does not decode it.
    """
    def good_number(name: str) -> float | None:
        sample = measurements.get(name)
        if not sample or sample.get("quality") != "GOOD":
            return None
        value = sample.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    alarm = good_number("alarm_code")
    warning = good_number("warning_code")
    frequency = good_number("output_frequency_hz")

    if alarm:
        return "FAULT"
    if warning:
        return "WARNING"
    if frequency is None:
        return "UNKNOWN"
    return "RUNNING" if frequency > 0.5 else "STOPPED"


def simulated_measurements() -> dict[str, dict[str, Any]]:
    phase = time.time() / 180
    frequency = 45 + math.sin(phase) * 4
    return {
        "run_state": {"value": "RUNNING", "unit": "state", "quality": "GOOD"},
        "output_frequency_hz": {"value": round(frequency, 2), "unit": "Hz", "quality": "GOOD"},
        "output_current_a": {"value": round(8.6 + math.sin(phase) * 0.6, 2), "unit": "A", "quality": "GOOD"},
        "output_voltage_v": {"value": round(398 + random.uniform(-2, 2), 1), "unit": "V", "quality": "GOOD"},
        "power_kw": {"value": round(4.6 + math.sin(phase) * 0.3, 2), "unit": "kW", "quality": "GOOD"},
        "power_factor": {"value": round(0.93 + random.uniform(-0.01, 0.01), 3), "unit": "ratio", "quality": "GOOD"},
        "dc_link_voltage_v": {"value": round(562 + random.uniform(-3, 3), 1), "unit": "V", "quality": "GOOD"},
        "speed_rpm": {"value": round(frequency * 30, 0), "unit": "rpm", "quality": "GOOD"},
        "heatsink_temp_c": {"value": round(47 + math.sin(phase) * 1.5, 1), "unit": "degC", "quality": "GOOD"},
        "motor_temperature_c": {"value": round(66 + math.sin(phase) * 2, 2), "unit": "degC", "quality": "GOOD"},
        "vibration_rms_mm_s": {"value": round(2.3 + abs(math.sin(phase)) * 0.3, 2), "unit": "mm/s", "quality": "GOOD"},
        "vibration_rms_g": {"value": round((2.3 + abs(math.sin(phase)) * 0.3) / 314.0, 4), "unit": "g", "quality": "GOOD"},
        "vibration_crest_factor": {"value": round(3.1 + random.uniform(-0.2, 0.2), 2), "unit": "ratio", "quality": "GOOD"},
        "vibration_dominant_hz": {"value": round(frequency, 1), "unit": "Hz", "quality": "GOOD"},
        "alarm_code": {"value": 0, "unit": "bitfield", "quality": "GOOD"},
        "warning_code": {"value": 0, "unit": "bitfield", "quality": "GOOD"},
        "sensor_status": {"value": "SIMULATED", "unit": None, "quality": "GOOD"},
    }


# --------------------------------------------------------------------------- #
# Payload
# --------------------------------------------------------------------------- #
def local_status(
    measurements: dict[str, dict[str, Any]], limits: dict[str, dict[str, float]]
) -> tuple[str, str]:
    level = "ok"
    breached: list[str] = []
    rank = {"ok": 0, "warning": 1, "critical": 2}
    for name, spec in limits.items():
        sample = measurements.get(name)
        if not sample or sample.get("quality") != "GOOD":
            continue
        value = sample.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        critical = spec.get("critical")
        warn = spec.get("warn")
        if critical is not None and value >= critical:
            level = "critical" if rank["critical"] > rank[level] else level
            breached.append(f"{name}:critical")
        elif warn is not None and value >= warn:
            level = "critical" if level == "critical" else "warning"
            breached.append(f"{name}:warning")
    return level, ",".join(breached)


def build_payload(config: dict[str, Any], reader: ModbusReader | None, sequence: int) -> dict[str, Any]:
    if config.get("simulation", False):
        measurements = simulated_measurements()
        source = "simulated"
    else:
        measurements: dict[str, dict[str, Any]] = {}
        if reader is not None:
            try:
                measurements.update(reader.read())
                if reader.last_total and reader.last_failed == 0:
                    modbus_state = "OK"
                elif reader.last_total and reader.last_failed == reader.last_total:
                    modbus_state = "UNAVAILABLE"
                else:
                    modbus_state = f"PARTIAL_FAIL_{reader.last_failed}_OF_{reader.last_total}"
            except Exception as exc:
                LOG.warning("Modbus poll failed; uploading sensor data only this cycle: %s", exc)
                modbus_state = "COMM_ERROR"
            measurements["modbus_status"] = {
                "value": modbus_state,
                "unit": None,
                "quality": "GOOD",
            }
        measurements.update(read_ds18b20(config.get("sensors", {}).get("ds18b20_device")))
        measurements.update(
            read_condition_file(
                config.get("sensors", {}).get("condition_file"),
                float(config.get("sensors", {}).get("condition_max_age_seconds", 15)),
            )
        )
        if any(name in measurements for name in ("alarm_code", "warning_code", "output_frequency_hz")):
            measurements["run_state"] = {
                "value": derive_run_state(measurements),
                "unit": "state",
                "quality": "GOOD",
            }
        source = "physical"

    limits = config.get("local_limits") or DEFAULT_LOCAL_LIMITS
    status, alarm = local_status(measurements, limits)
    return {
        "message_id": str(uuid.uuid4()),
        "observed_at": utc_now(),
        "tenant_id": config.get("tenant_id", "danfoss-demo"),
        "site_id": config["site_id"],
        "drive_id": config["drive_id"],
        "gateway_id": config["gateway_id"],
        "source": source,
        "sequence": sequence,
        "edge_status": status,
        "edge_alarm": alarm or None,
        "measurements": measurements,
    }


# --------------------------------------------------------------------------- #
# Upload
# --------------------------------------------------------------------------- #
class Uploader:
    def __init__(self, cloud: dict[str, Any]) -> None:
        self.cloud = cloud
        self.session = requests.Session()
        self.next_attempt = 0.0
        self.token = os.getenv(cloud.get("token_env", "FC301_GATEWAY_TOKEN"), "")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": "drivewatch-gateway/1.0"}
        if self.token:
            headers["X-Gateway-Token"] = self.token
        return headers

    def flush(self, outbox: Outbox) -> int:
        if self.cloud.get("require_token", True) and not self.token:
            raise RuntimeError(
                f"Missing gateway secret in environment variable {self.cloud.get('token_env', 'FC301_GATEWAY_TOKEN')}"
            )
        if time.time() < self.next_attempt:
            return 0

        sent = 0
        verify: bool | str = self.cloud.get("ca_bundle") or True
        for message_id, serialized in outbox.pending():
            try:
                response = self.session.post(
                    self.cloud["ingest_url"],
                    data=serialized,
                    headers=self._headers(),
                    timeout=float(self.cloud.get("timeout_seconds", 10)),
                    verify=verify,
                )
                if response.status_code not in (200, 202):
                    raise RuntimeError(f"HTTP {response.status_code}: {response.text[:160]}")
                outbox.sent(message_id)  # cloud deduplicates message_id
                sent += 1
            except (requests.RequestException, RuntimeError) as exc:
                attempts = outbox.failed_attempt(message_id)
                backoff = min(300.0, 5.0 * (2 ** min(attempts, 6)))
                self.next_attempt = time.time() + backoff
                LOG.warning(
                    "Cloud delivery deferred for %s (attempt %s, retry in %.0fs): %s",
                    message_id,
                    attempts,
                    backoff,
                    exc,
                )
                break
        return sent


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run(config: dict[str, Any]) -> None:
    global RUNNING
    outbox = Outbox(config.get("spool_path", "/var/lib/fc301-gateway/outbox.db"), int(config.get("max_outbox_rows", 200_000)))
    reader = ModbusReader(config["modbus"]) if (not config.get("simulation", False) and config.get("modbus")) else None
    uploader = Uploader(config["cloud"])
    interval = max(1.0, float(config.get("poll_interval_seconds", 5)))
    sequence = int(time.time() * 1000) % 1_000_000_000

    LOG.info(
        "Gateway %s started for drive %s (source=%s, interval=%.1fs, backend=%s)",
        config["gateway_id"],
        config["drive_id"],
        "simulation" if config.get("simulation") else "physical",
        interval,
        config["cloud"]["ingest_url"],
    )

    try:
        while RUNNING:
            start = time.monotonic()
            try:
                sequence += 1
                payload = build_payload(config, reader, sequence)
                outbox.add(payload)
                delivered = uploader.flush(outbox)
                if delivered:
                    LOG.info("Delivered %s message(s); queue depth %s", delivered, outbox.depth())
                if payload["edge_status"] != "ok":
                    LOG.warning("LOCAL %s: %s", payload["edge_status"].upper(), payload.get("edge_alarm"))
            except Exception as exc:
                LOG.exception("Gateway cycle failed; collected data stays in the outbox: %s", exc)
            elapsed = time.monotonic() - start
            time.sleep(max(0.0, interval - elapsed))
    finally:
        outbox.close()
        if reader is not None:
            try:
                reader.client.close()
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Danfoss FC 301/302 edge gateway")
    parser.add_argument("--config", default="/etc/fc301-gateway/config.json")
    parser.add_argument("--once", action="store_true", help="build one payload, print it and exit")
    args = parser.parse_args()

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    with open(args.config, encoding="utf-8-sig") as source:
        config = json.load(source)
    for required in ("gateway_id", "site_id", "drive_id", "cloud"):
        if required not in config:
            raise SystemExit(f"Missing required configuration field: {required}")
    if "ingest_url" not in config.get("cloud", {}):
        raise SystemExit("Missing required configuration field: cloud.ingest_url")

    if args.once:
        reader = ModbusReader(config["modbus"]) if (not config.get("simulation", False) and config.get("modbus")) else None
        print(json.dumps(build_payload(config, reader, 0), indent=2))
        return

    signal.signal(signal.SIGTERM, lambda *_: setattr(sys.modules[__name__], "RUNNING", False))
    signal.signal(signal.SIGINT, lambda *_: setattr(sys.modules[__name__], "RUNNING", False))
    run(config)


if __name__ == "__main__":
    main()
