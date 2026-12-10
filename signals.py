"""Canonical signal names, storage columns and display units.

One source of truth shared by ingestion, the dashboard API, the simulator and
the edge gateway documentation. Adding a signal means adding one entry here and
one column in schema.sql (SQLite DDL lives in db.py).
"""

from __future__ import annotations

SIGNALS: dict[str, dict[str, object]] = {
    # name                        column          unit     kind
    "run_state":                 {"column": "run_state",  "unit": "state", "kind": "text"},
    "status_word":               {"column": "status_word", "unit": "bitfield", "kind": "num", "integer": True},
    "output_frequency_hz":       {"column": "freq_hz",    "unit": "Hz",    "kind": "num"},
    "output_current_a":          {"column": "current_a",  "unit": "A",     "kind": "num"},
    "output_voltage_v":          {"column": "voltage_v",  "unit": "V",     "kind": "num"},
    "power_kw":                  {"column": "power_kw",   "unit": "kW",    "kind": "num"},
    "power_factor":              {"column": "power_factor", "unit": "ratio", "kind": "num"},
    "dc_link_voltage_v":         {"column": "dc_link_v",  "unit": "V",     "kind": "num"},
    "speed_rpm":                 {"column": "speed_rpm",  "unit": "rpm",   "kind": "num"},
    "heatsink_temp_c":           {"column": "heatsink_c", "unit": "degC",  "kind": "num"},
    "motor_temperature_c":       {"column": "motor_c",    "unit": "degC",  "kind": "num"},
    "vibration_rms_mm_s":        {"column": "vib_rms_mm_s", "unit": "mm/s", "kind": "num"},
    "vibration_rms_g":           {"column": "vib_rms_g",  "unit": "g",     "kind": "num"},
    "vibration_crest_factor":    {"column": "vib_crest",  "unit": "ratio", "kind": "num"},
    "vibration_dominant_hz":     {"column": "vib_dom_hz", "unit": "Hz",    "kind": "num"},
    "alarm_code":                {"column": "alarm_code", "unit": "bitfield", "kind": "num", "integer": True},
    "warning_code":              {"column": "warning_code", "unit": "bitfield", "kind": "num", "integer": True},
}

# Order used by the dashboard detail tiles.
DISPLAY_ORDER = [
    "run_state",
    "output_frequency_hz",
    "output_current_a",
    "output_voltage_v",
    "power_kw",
    "power_factor",
    "dc_link_voltage_v",
    "speed_rpm",
    "heatsink_temp_c",
    "motor_temperature_c",
    "vibration_rms_mm_s",
    "vibration_rms_g",
    "vibration_crest_factor",
    "vibration_dominant_hz",
    "alarm_code",
    "warning_code",
]

# Human labels used by API consumers and the dashboard.
LABELS = {
    "run_state": "Run state",
    "status_word": "Drive status word",
    "output_frequency_hz": "Output frequency",
    "output_current_a": "Output current",
    "output_voltage_v": "Output voltage",
    "power_kw": "Power",
    "power_factor": "Power factor",
    "dc_link_voltage_v": "DC-link voltage",
    "speed_rpm": "Speed",
    "heatsink_temp_c": "Heatsink temperature",
    "motor_temperature_c": "Motor temperature",
    "vibration_rms_mm_s": "Vibration RMS",
    "vibration_rms_g": "Vibration RMS (accel.)",
    "vibration_crest_factor": "Vibration crest factor",
    "vibration_dominant_hz": "Dominant vibration frequency",
    "alarm_code": "Drive alarm word",
    "warning_code": "Drive warning word",
}


def column(name: str) -> str:
    return SIGNALS[name]["column"]


def unit(name: str) -> str:
    return SIGNALS[name]["unit"]


def is_numeric(name: str) -> bool:
    return SIGNALS.get(name, {}).get("kind") == "num"
