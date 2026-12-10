#!/usr/bin/env python3
"""End-to-end smoke test for a running DriveWatch service.

Run against the local laptop server first, then against Render:

    python tools/smoke_test.py --base-url http://127.0.0.1:8000
    python tools/smoke_test.py --base-url https://your-service.onrender.com

It posts SIMULATED telemetry using a clearly named smoke-test drive, verifies
idempotent ingestion, then checks the dashboard API. It never sends a physical
message unless --token is supplied.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime, timezone

import requests

DRIVE_ID = "FC301-SMOKE-01"


def measurements(frequency: float = 45.0) -> dict:
    current = 8.4
    return {
        "run_state": {"value": "RUNNING", "unit": "state", "quality": "GOOD"},
        "output_frequency_hz": {"value": frequency, "unit": "Hz", "quality": "GOOD"},
        "output_current_a": {"value": current, "unit": "A", "quality": "GOOD"},
        "output_voltage_v": {"value": 398.2, "unit": "V", "quality": "GOOD"},
        "power_kw": {"value": round(current * 0.55, 2), "unit": "kW", "quality": "GOOD"},
        "power_factor": {"value": 0.93, "unit": "ratio", "quality": "GOOD"},
        "dc_link_voltage_v": {"value": 562.0, "unit": "V", "quality": "GOOD"},
        "speed_rpm": {"value": round(frequency * 30, 1), "unit": "rpm", "quality": "GOOD"},
        "heatsink_temp_c": {"value": 47.5, "unit": "degC", "quality": "GOOD"},
        "motor_temperature_c": {"value": 66.4, "unit": "degC", "quality": "GOOD"},
        "vibration_rms_mm_s": {"value": 2.1, "unit": "mm/s", "quality": "GOOD"},
        "vibration_rms_g": {"value": 0.0067, "unit": "g", "quality": "GOOD"},
        "vibration_crest_factor": {"value": 3.1, "unit": "ratio", "quality": "GOOD"},
        "vibration_dominant_hz": {"value": frequency / 2, "unit": "Hz", "quality": "GOOD"},
        "alarm_code": {"value": 0, "unit": "bitfield", "quality": "GOOD"},
        "warning_code": {"value": 0, "unit": "bitfield", "quality": "GOOD"},
    }


def payload(message_id: str, physical: bool) -> dict:
    body = {
        "message_id": message_id,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "tenant_id": "danfoss-demo",
        "site_id": "smoke-test",
        "drive_id": DRIVE_ID,
        "gateway_id": "smoke-test-gateway",
        "source": "physical" if physical else "simulated",
        "sequence": 1,
        "edge_status": "ok",
        "measurements": measurements(),
    }
    return body


def main() -> int:
    parser = argparse.ArgumentParser(description="DriveWatch end-to-end smoke test")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", help="gateway token; required when the server configures one")
    parser.add_argument("--physical", action="store_true", help="mark the test message source=physical")
    parser.add_argument("--auth", help="dashboard Basic auth as user:password")
    args = parser.parse_args()
    if args.physical and not args.token:
        parser.error("--physical requires --token")

    base = args.base_url.rstrip("/")
    session = requests.Session()
    if args.auth:
        user, _, password = args.auth.partition(":")
        session.auth = (user, password)
    headers = {"X-Gateway-Token": args.token} if args.token else {}
    physical = bool(args.physical and args.token)
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'PASS' if condition else 'FAIL'}] {name}{(' - ' + detail) if detail else ''}")
        if not condition:
            failures.append(name)

    try:
        health = session.get(f"{base}/api/health", timeout=90)
        check("health endpoint", health.status_code == 200, f"HTTP {health.status_code}")
        if health.ok:
            data = health.json()
            print(f"       backend={data.get('database')} version={data.get('version')}")

        message_id = str(uuid.uuid4())
        first = session.post(f"{base}/api/v1/ingest/telemetry", json=payload(message_id, physical), headers=headers, timeout=90)
        check("ingest accepted", first.status_code == 202, f"HTTP {first.status_code} {first.text[:120]}")
        if first.ok:
            check("ingest is new", first.json().get("accepted") is True)

        duplicate = session.post(f"{base}/api/v1/ingest/telemetry", json=payload(message_id, physical), headers=headers, timeout=90)
        if duplicate.ok:
            body = duplicate.json()
            check("duplicate rejected idempotently", body.get("accepted") is False and body.get("duplicate") is True)
        else:
            check("duplicate rejected idempotently", False, f"HTTP {duplicate.status_code}")

        drives = session.get(f"{base}/api/v1/drives", timeout=90)
        check("fleet endpoint", drives.status_code == 200, f"HTTP {drives.status_code}")
        found = any(item.get("drive_id") == DRIVE_ID for item in drives.json()) if drives.ok else False
        check("smoke drive visible", found)

        latest = session.get(f"{base}/api/v1/drives/{DRIVE_ID}/latest", timeout=90)
        if latest.ok:
            metrics = latest.json().get("metrics", {})
            check("latest telemetry", "motor_temperature_c" in metrics and "vibration_rms_mm_s" in metrics)
        else:
            check("latest telemetry", False, f"HTTP {latest.status_code}")

        trends = session.get(f"{base}/api/v1/drives/{DRIVE_ID}/trends?hours=24", timeout=90)
        check("trend endpoint", trends.status_code == 200, f"HTTP {trends.status_code}")

        events = session.get(f"{base}/api/v1/drives/{DRIVE_ID}/events", timeout=90)
        check("events endpoint", events.status_code == 200, f"HTTP {events.status_code}")

        gateways = session.get(f"{base}/api/v1/system/gateways", timeout=90)
        check("gateways endpoint", gateways.status_code == 200, f"HTTP {gateways.status_code}")

        dashboard = session.get(f"{base}/", timeout=90)
        check("dashboard served", dashboard.status_code == 200 and "DriveWatch" in dashboard.text)
    except requests.RequestException as exc:
        print(f"[FAIL] request error: {exc}")
        failures.append("request error")

    print()
    if failures:
        print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("All checks passed.")
    print(f"Clean up the test drive when finished:\n  DELETE FROM telemetry WHERE drive_id = '{DRIVE_ID}';\n  DELETE FROM events WHERE drive_id = '{DRIVE_ID}';")
    return 0


if __name__ == "__main__":
    sys.exit(main())
