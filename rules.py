"""Cloud-side condition rules.

These are deliberately declarative so that site engineers can review the limits
without reading application code. Every value here is a PROTOTYPE placeholder for
the bench drive (Danfoss FC-302 5.5 kW, 13 A rated output, 3x380-500 V, 50 Hz;
motor nameplate pending) and must be replaced with approved motor/drive/sensor
limits before any real use.

Rules are not a safety function and never replace the drive's built-in protection.
"""

from __future__ import annotations

import os
from typing import Any

# Consecutive samples beyond a limit before the cloud opens an incident.
# At the default 5 s gateway interval this is 15 s of persistence.
PERSISTENCE_SAMPLES = max(1, int(os.getenv("RULE_PERSISTENCE_SAMPLES", "3")))

LIMITS: dict[str, dict[str, Any]] = {
    "output_current_a": {
        "label": "Output current",
        "warn_high": 13.0,
        "critical_high": 14.0,
        "note": "Provisional drive-side limit from the FC-302 13 A rated output; tighten to the motor FLA once the motor nameplate is supplied.",
    },
    "motor_temperature_c": {
        "label": "Motor housing temperature",
        "warn_high": 80.0,
        "critical_high": 90.0,
        "note": "DS18B20 housing measurement, not winding temperature.",
    },
    "heatsink_temp_c": {
        "label": "Drive heatsink temperature",
        "warn_high": 80.0,
        "critical_high": 90.0,
        "note": "The FC 300 trips near 100 degC; stay below the drive's own limit.",
    },
    "vibration_rms_mm_s": {
        "label": "Vibration velocity (RMS)",
        "warn_high": 4.5,
        "critical_high": 7.1,
        "note": "Illustrative ISO 10816 class I bands; verify sensor bandwidth and mounting.",
    },
    "vibration_rms_g": {
        "label": "Vibration acceleration (RMS)",
        "warn_high": 0.10,
        "critical_high": 0.20,
        "note": "Acceleration trend limit; the mm/s equivalent depends on frequency (0.14 g is about 4.5 mm/s at 50 Hz). MPU6050 estimate only.",
    },
    "power_factor": {
        "label": "Power factor",
        "warn_low": 0.80,
        "critical_low": 0.70,
        "note": "Only meaningful under load; suppress during low-load operation at site level.",
    },
}


def evaluate(measurements: dict[str, Any]) -> list[dict[str, Any]]:
    """Return candidate (not yet persisted) rule violations for one payload.

    ``measurements`` maps signal name -> object/dict with ``value`` and
    ``quality``. Non-good or non-numeric values are ignored.
    """
    candidates: list[dict[str, Any]] = []
    for name, spec in LIMITS.items():
        sample = measurements.get(name)
        if sample is None:
            continue
        quality = _field(sample, "quality", "GOOD")
        value = _field(sample, "value", None)
        if quality != "GOOD" or not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        value = float(value)

        severity: str | None = None
        threshold: float | None = None
        direction = ""

        critical_high = spec.get("critical_high")
        warn_high = spec.get("warn_high")
        critical_low = spec.get("critical_low")
        warn_low = spec.get("warn_low")

        if critical_high is not None and value >= critical_high:
            severity, threshold, direction = "CRITICAL", critical_high, "high"
        elif warn_high is not None and value >= warn_high:
            severity, threshold, direction = "WARNING", warn_high, "high"
        elif critical_low is not None and value <= critical_low:
            severity, threshold, direction = "CRITICAL", critical_low, "low"
        elif warn_low is not None and value <= warn_low:
            severity, threshold, direction = "WARNING", warn_low, "low"

        if severity is None or threshold is None:
            continue

        comparator = ">=" if direction == "high" else "<="
        candidates.append(
            {
                "metric": name,
                "severity": severity,
                "value": value,
                "threshold": float(threshold),
                "direction": direction,
                "rule_id": f"{name}_{direction}_{severity.lower()}_sustained",
                "title": f"{spec['label']} {'above' if direction == 'high' else 'below'} limit",
                "detail": (
                    f"{spec['label']} measured {value:.3f} {_unit(name)} "
                    f"({comparator} {threshold:.3f}) for at least {PERSISTENCE_SAMPLES} consecutive samples. "
                    f"Prototype threshold - verify against approved limits."
                ),
            }
        )
    return candidates


def _field(sample: Any, key: str, default: Any) -> Any:
    if isinstance(sample, dict):
        return sample.get(key, default)
    return getattr(sample, key, default)


def _unit(name: str) -> str:
    from signals import unit

    return unit(name)
