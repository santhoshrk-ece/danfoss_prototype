#!/usr/bin/env python3
"""MPU6050 vibration feature daemon for the Raspberry Pi.

The MPU6050 is a low-cost MEMS accelerometer. With a 1 kHz target sample rate it
gives a usable band of roughly 10-250 Hz after the digital low-pass filter. That
covers 1x/2x/3x running speed (imbalance, misalignment, looseness trends) for a
50 Hz machine - it does NOT cover bearing fault frequencies (typically 1-10 kHz).
Do not present the output as a validated vibration-analysis measurement.

Output: an atomically replaced JSON file consumed by edge/gateway.py:

    {"vibration_rms_g": 0.0431, "vibration_rms_mm_s": 1.87, ...}

Usage:
    python3 mpu6050_features.py --out /var/lib/fc301-gateway/condition.json
    python3 mpu6050_features.py --once 5 --rate 1000 --window 1.0 --print
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError:  # pragma: no cover - checked at runtime
    np = None

try:
    from smbus2 import SMBus
except ImportError:  # pragma: no cover - checked at runtime
    SMBus = None

RUNNING = True

# MPU6050 registers
PWR_MGMT_1 = 0x6B
SMPLRT_DIV = 0x19
CONFIG = 0x1A
ACCEL_CONFIG = 0x1C
ACCEL_XOUT_H = 0x3B

RANGE_CODES = {2: 0x00, 4: 0x08, 8: 0x10, 16: 0x18}
# DLPF setting -> accelerometer bandwidth (Hz). Higher bandwidth needs a higher
# sample rate, so keep 0x01 (184 Hz) for 1 kHz sampling.
DLPF_CODES = {260: 0x00, 184: 0x01, 94: 0x02, 44: 0x03, 21: 0x04, 10: 0x05, 5: 0x06}


class MPU6050:
    def __init__(self, bus: int = 1, address: int = 0x68, accel_range: int = 4, dlpf_hz: int = 184) -> None:
        if SMBus is None:
            raise SystemExit("smbus2 is not installed: pip install -r edge/requirements-sensors.txt")
        if accel_range not in RANGE_CODES:
            raise SystemExit(f"accel_range must be one of {sorted(RANGE_CODES)}")
        if dlpf_hz not in DLPF_CODES:
            raise SystemExit(f"dlpf_hz must be one of {sorted(DLPF_CODES)}")
        self.bus = SMBus(bus)
        self.address = address
        self.scale = 32768.0 / accel_range  # LSB per g
        self._write(PWR_MGMT_1, 0x00)  # wake, internal 8 MHz oscillator
        time.sleep(0.1)
        self._write(SMPLRT_DIV, 0x00)  # 1 kHz sample rate
        self._write(CONFIG, DLPF_CODES[dlpf_hz])
        self._write(ACCEL_CONFIG, RANGE_CODES[accel_range])
        time.sleep(0.05)

    def _write(self, register: int, value: int) -> None:
        self.bus.write_byte_data(self.address, register, value)

    def read_accel(self) -> tuple[float, float, float]:
        data = self.bus.read_i2c_block_data(self.address, ACCEL_XOUT_H, 6)
        raw = [(data[i] << 8) | data[i + 1] for i in (0, 2, 4)]
        signed = [value - 65536 if value >= 32768 else value for value in raw]
        return tuple(value / self.scale for value in signed)  # type: ignore[return-value]

    def close(self) -> None:
        try:
            self.bus.close()
        except Exception:
            pass


def velocity_rms_mm_s(signal: "np.ndarray", fs: float, band: tuple[float, float]) -> float:
    """Band-limited velocity RMS estimate from an acceleration signal.

    Acceleration (g) is converted to velocity (mm/s) per spectral line by dividing
    the acceleration RMS by 2*pi*f. Power is normalised with the window's mean
    square so that a pure tone gives the correct RMS instead of the ~22% high
    result produced by naive Hann amplitude summation.

    This is an engineering estimate for trend monitoring, not a calibrated
    ISO 10816 measurement.
    """
    n = len(signal)
    if n < 32 or fs <= 0:
        return 0.0
    window = np.hanning(n)
    window_power = float(np.sum(window**2))
    if window_power <= 0:
        return 0.0
    spectrum = np.fft.rfft((signal - signal.mean()) * window)
    freqs = np.fft.rfftfreq(n, d=1.0 / fs)
    mask = (freqs >= band[0]) & (freqs <= min(band[1], fs * 0.45))
    if not mask.any():
        return 0.0
    # One-sided acceleration RMS (g) per bin, corrected for the window power.
    accel_rms_g = np.sqrt(2.0 * np.abs(spectrum[mask]) ** 2 / (n * window_power))
    velocity_rms = (accel_rms_g * 9.80665) / (2.0 * np.pi * np.maximum(freqs[mask], 1e-9))  # m/s
    return math.sqrt(float(np.sum(velocity_rms**2))) * 1000.0


def compute_features(
    x: "np.ndarray",
    y: "np.ndarray",
    z: "np.ndarray",
    fs: float,
    band: tuple[float, float] = (10.0, 250.0),
) -> dict[str, float]:
    """AC-coupled RMS, crest factor and dominant frequency for one window."""
    if np is None:
        raise SystemExit("numpy is not installed: pip install -r edge/requirements-sensors.txt")
    x = np.asarray(x, dtype=float) - float(np.mean(x))
    y = np.asarray(y, dtype=float) - float(np.mean(y))
    z = np.asarray(z, dtype=float) - float(np.mean(z))

    rms_axes = [math.sqrt(float(np.mean(axis**2))) for axis in (x, y, z)]
    rms_vector = math.sqrt(sum(value**2 for value in rms_axes))
    peak_vector = float(np.max(np.sqrt(x**2 + y**2 + z**2)))
    crest = peak_vector / rms_vector if rms_vector > 1e-9 else 0.0

    velocity = math.sqrt(
        sum(velocity_rms_mm_s(axis, fs, band) ** 2 for axis in (x, y, z))
    )

    dominant_hz = 0.0
    if fs > 0 and len(x) >= 64:
        window = np.hanning(len(x))
        best_axis = (x, y, z)[max(range(3), key=lambda index: rms_axes[index])]
        spectrum = np.abs(np.fft.rfft((best_axis - best_axis.mean()) * window))
        freqs = np.fft.rfftfreq(len(best_axis), d=1.0 / fs)
        mask = (freqs >= band[0]) & (freqs <= min(band[1], fs * 0.45))
        if mask.any():
            dominant_hz = float(freqs[mask][int(np.argmax(spectrum[mask]))])

    return {
        "vibration_rms_g": round(rms_vector, 5),
        "vibration_rms_mm_s": round(velocity, 3),
        "vibration_crest_factor": round(crest, 3),
        "vibration_dominant_hz": round(dominant_hz, 2),
        "vibration_sample_rate_hz": round(fs, 1),
        "vibration_samples": len(x),
    }


def capture(sensor: MPU6050, seconds: float, target_rate: float) -> tuple[list, list, list, float]:
    """Blocking capture at approximately target_rate. Returns samples and real fs."""
    if np is None:
        raise SystemExit("numpy is not installed: pip install -r edge/requirements-sensors.txt")
    x: list[float] = []
    y: list[float] = []
    z: list[float] = []
    period = 1.0 / target_rate
    start = time.monotonic()
    next_sample = start
    while time.monotonic() - start < seconds:
        ax, ay, az = sensor.read_accel()
        x.append(ax)
        y.append(ay)
        z.append(az)
        next_sample += period
        delay = next_sample - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_sample = time.monotonic()  # running behind; do not sleep
    elapsed = max(time.monotonic() - start, 1e-6)
    return x, y, z, len(x) / elapsed


def write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def run(args: argparse.Namespace) -> None:
    global RUNNING
    sensor = MPU6050(args.bus, args.address, args.range, args.dlpf)
    out = Path(args.out)
    windows = args.once if args.once else 0
    print(
        f"MPU6050 on i2c-{args.bus} @0x{args.address:02x}: ±{args.range}g, DLPF {args.dlpf} Hz, "
        f"target {args.rate} Hz, window {args.window}s, band {args.band[0]}-{args.band[1]} Hz",
        flush=True,
    )
    try:
        while RUNNING:
            x, y, z, fs = capture(sensor, args.window, args.rate)
            features = compute_features(x, y, z, fs, args.band)
            features["vibration_window_s"] = round(args.window, 3)
            features["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            write_atomic(out, features)
            if args.print:
                print(json.dumps(features), flush=True)
            if windows:
                windows -= 1
                if windows <= 0:
                    break
    finally:
        sensor.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="MPU6050 vibration feature daemon (trend monitoring only)")
    parser.add_argument("--bus", type=int, default=1)
    parser.add_argument("--address", type=lambda value: int(value, 0), default=0x68)
    parser.add_argument("--range", type=int, default=4, choices=sorted(RANGE_CODES), dest="range")
    parser.add_argument("--dlpf", type=int, default=184, choices=sorted(DLPF_CODES), help="accelerometer bandwidth (Hz)")
    parser.add_argument("--rate", type=float, default=1000.0, help="target sample rate (Hz)")
    parser.add_argument("--window", type=float, default=1.0, help="feature window (seconds)")
    parser.add_argument("--band", type=float, nargs=2, default=(10.0, 250.0), metavar=("LOW", "HIGH"))
    parser.add_argument("--out", default="/var/lib/fc301-gateway/condition.json")
    parser.add_argument("--once", type=int, default=0, help="stop after N windows (0 = run forever)")
    parser.add_argument("--print", action="store_true", help="print each window to stdout")
    args = parser.parse_args()

    def stop(*_: Any) -> None:
        global RUNNING
        RUNNING = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    run(args)


if __name__ == "__main__":
    sys.exit(main())
