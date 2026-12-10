#!/usr/bin/env python3
"""DS18B20 helper for the Raspberry Pi 1-Wire bus.

The gateway reads the sensor file directly; this script exists for bench setup
and troubleshooting:

    # list every sensor on the bus
    python3 ds18b20_read.py --list

    # read one sensor five times, one second apart
    python3 ds18b20_read.py --device /sys/bus/w1/devices/28-xxxxxxxxxxxx/w1_slave --watch 5

Wiring (DS18B20 in TO-92 or a waterproof probe):

    VDD  -> 3.3 V (physical pin 1 or 17)
    GND  -> GND   (physical pin 6, 9, 14, ...)
    DQ   -> GPIO4 (physical pin 7) with a 4.7 kOhm pull-up to 3.3 V

Enable the bus with ``sudo raspi-config`` -> Interface Options -> 1-Wire, or add
``dtoverlay=w1-gpio`` to /boot/firmware/config.txt and reboot.
"""

from __future__ import annotations

import argparse
import glob
import sys
import time
from pathlib import Path

W1_ROOT = Path("/sys/bus/w1/devices")
PLAUSIBLE_RANGE = (-55.0, 150.0)


def find_devices() -> list[Path]:
    return sorted(Path(path) for path in glob.glob(str(W1_ROOT / "28-*" / "w1_slave")))


def read_celsius(device: str | Path) -> float:
    """Read one DS18B20 sample, validating the CRC and the value range."""
    raw = Path(device).read_text(encoding="ascii")
    first_line, _, second_line = raw.partition("\n")
    if "YES" not in first_line:
        raise ValueError("CRC check failed - check wiring and the 4.7 kOhm pull-up")
    if "t=" not in second_line:
        raise ValueError("no temperature field in the sensor response")
    celsius = int(second_line.rsplit("t=", 1)[1].strip()) / 1000.0
    low, high = PLAUSIBLE_RANGE
    if not low <= celsius <= high:
        raise ValueError(f"implausible temperature {celsius:.3f} degC")
    return celsius


def main() -> int:
    parser = argparse.ArgumentParser(description="Read DS18B20 temperature sensors on a Raspberry Pi")
    parser.add_argument("--list", action="store_true", help="list discovered 28-* sensors and exit")
    parser.add_argument("--device", help="path to w1_slave (default: first discovered sensor)")
    parser.add_argument("--watch", type=int, default=1, metavar="N", help="take N readings (default 1)")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between readings")
    args = parser.parse_args()

    if args.list:
        devices = find_devices()
        if not devices:
            print("No DS18B20 found. Is the 1-Wire overlay enabled and the pull-up fitted?")
            return 1
        for device in devices:
            print(f"{device.parent.name}\t{device}")
        return 0

    device = args.device
    if not device:
        devices = find_devices()
        if not devices:
            print("No DS18B20 found. Pass --device or enable the 1-Wire overlay.", file=sys.stderr)
            return 1
        device = str(devices[0])
        print(f"Using {device.parent.name}", file=sys.stderr)

    failures = 0
    for index in range(max(1, args.watch)):
        try:
            print(f"{time.strftime('%H:%M:%S')}  {read_celsius(device):7.3f} degC", flush=True)
        except (OSError, ValueError) as exc:
            failures += 1
            print(f"{time.strftime('%H:%M:%S')}  READ FAILED: {exc}", file=sys.stderr, flush=True)
        if index + 1 < args.watch:
            time.sleep(max(0.0, args.interval))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
