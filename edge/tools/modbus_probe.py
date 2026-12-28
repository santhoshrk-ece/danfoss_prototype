#!/usr/bin/env python3
"""Read-only Modbus RTU probe for Danfoss FC 301/302.

Purpose: verify register addresses and scaling on the real drive BEFORE trusting
the gateway configuration. The tool only issues function 03 (read holding
registers). It cannot write to the drive.

Typical bench session:

    # probe the planned readout parameters, address and address-1
    python3 modbus_probe.py --port /dev/ttyUSB0 --parameter 16-14 --parameter 16-13

    # sweep the 16-xx readout block in steps of 10 (parameter x 10)
    python3 modbus_probe.py --port /dev/ttyUSB0 --scan 16000 16400 --step 10

    # decode two-register values as int32 / uint32
    python3 modbus_probe.py --port /dev/ttyUSB0 --address 16900 --count 2 --kind uint32

Compare every value against the drive's LCP display while the motor is running.
Record the agreed addresses/scales in edge/config.example.json.
"""

from __future__ import annotations

import argparse
import struct
import sys
from typing import Any

try:
    from pymodbus.client import ModbusSerialClient
except ImportError:
    print("pymodbus is not installed: pip install -r edge/requirements.txt", file=sys.stderr)
    raise SystemExit(2)


def parse_parameter(text: str) -> int:
    """'16-14' -> 16140, '16140' -> 16140."""
    cleaned = text.strip().replace("P", "").replace("p", "")
    if "-" in cleaned:
        group, number = cleaned.split("-", 1)
        return int(group) * 1000 + int(number) * 10
    return int(cleaned)


def decode(registers: list[int], kind: str) -> float | int:
    kind = kind.lower()
    if kind == "uint16":
        return registers[0]
    if kind == "int16":
        return struct.unpack(">h", struct.pack(">H", registers[0]))[0]
    if kind == "uint32":
        return (registers[0] << 16) | registers[1]
    if kind == "int32":
        return struct.unpack(">i", struct.pack(">I", (registers[0] << 16) | registers[1]))[0]
    if kind == "float32":
        return round(struct.unpack(">f", struct.pack(">I", (registers[0] << 16) | registers[1]))[0], 6)
    raise ValueError(f"unknown kind: {kind}")


def read(client: Any, address: int, count: int, slave: int) -> Any:
    try:
        return client.read_holding_registers(address=address, count=count, device_id=slave)
    except TypeError:  # pymodbus < 3.7 uses `slave`
        return client.read_holding_registers(address=address, count=count, slave=slave)


def show(client: Any, address: int, count: int, kind: str, slave: int, label_prefix: str = "") -> bool:
    try:
        result = read(client, address, count, slave)
    except Exception as exc:
        print(f"{label_prefix}0x{address:04X} ({address:5d})  COMM ERROR: {type(exc).__name__}: {exc}")
        return False
    regs = getattr(result, "registers", None)
    if result.isError() or regs is None or len(regs) < count:
        code = getattr(result, "code", None)
        detail = str(result)[:100]
        print(f"{label_prefix}0x{address:04X} ({address:5d})  EXCEPTION code={code}: {detail}")
        return False
    raw = list(regs)
    try:
        value = decode(raw, kind)
    except (ValueError, struct.error) as exc:
        print(f"{label_prefix}0x{address:04X} ({address:5d})  raw={raw}  decode failed: {exc}")
        return False
    print(f"{label_prefix}0x{address:04X} ({address:5d})  raw={raw}  {kind}={value}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Modbus RTU probe for Danfoss FC 301/302")
    parser.add_argument("--port", default="/dev/ttyUSB0", help="serial device, e.g. /dev/ttyUSB0 or COM5")
    parser.add_argument("--baud", type=int, default=9600)
    parser.add_argument("--parity", default="E", choices=["N", "E", "O"])
    parser.add_argument("--stopbits", type=int, default=1, choices=[1, 2])
    parser.add_argument("--bytesize", type=int, default=8, choices=[7, 8])
    parser.add_argument("--timeout", type=float, default=1.0)
    parser.add_argument("--slave", type=int, default=1, help="Modbus slave id (drive P8-31)")
    parser.add_argument("--address", type=lambda value: int(value, 0), help="register address")
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--kind", default="uint16", choices=["uint16", "int16", "uint32", "int32", "float32"])
    parser.add_argument("--parameter", action="append", default=[], help="Danfoss parameter, e.g. 16-14 (repeatable)")
    parser.add_argument("--minus-one", action="store_true", help="also probe address-1 (holding-register offset ambiguity)")
    parser.add_argument(
        "--both",
        action="store_true",
        help="for each parameter, probe both address and address-1 as uint16 and uint32 (compare with LCP)",
    )
    parser.add_argument("--scan", nargs=2, type=lambda value: int(value, 0), metavar=("START", "END"))
    parser.add_argument("--step", type=int, default=10)
    args = parser.parse_args()

    client = ModbusSerialClient(
        port=args.port,
        baudrate=args.baud,
        parity=args.parity,
        stopbits=args.stopbits,
        bytesize=args.bytesize,
        timeout=args.timeout,
    )
    if not client.connect():
        print(f"Cannot open {args.port}. Check the adapter, permissions (dialout) and cabling.", file=sys.stderr)
        return 1

    print(
        f"Probing {args.port} at {args.baud} {args.bytesize}{args.parity}{args.stopbits}, "
        f"slave {args.slave} (read-only, function 03)"
    )
    found = 0
    try:
        targets: list[int] = []
        for parameter in args.parameter:
            targets.append(parse_parameter(parameter))
        if args.address is not None:
            targets.append(args.address)
        if args.scan:
            start, end = args.scan
            targets.extend(range(start, end + 1, max(1, args.step)))
        if args.both and not targets:
            targets.extend(parse_parameter(p) for p in ("16-03", "16-10", "16-12", "16-13", "16-14", "16-17", "16-30", "16-34"))

        if not targets:
            parser.error("provide --parameter, --address, --scan or --both")

        for address in targets:
            number = address // 10
            if address % 10 == 0 and number >= 1000:
                label = f"parameter {number // 100}-{number % 100:02d}"
            else:
                label = f"address {address}"
            print(f"{label}:")
            if args.both:
                for addr in (address, address - 1):
                    for kind, count in (("uint16", 1), ("uint32", 2)):
                        if show(client, addr, count, kind, args.slave, label_prefix="  "):
                            found += 1
            else:
                if show(client, address, args.count, args.kind, args.slave, label_prefix="  "):
                    found += 1
                if args.minus_one and show(client, address - 1, args.count, args.kind, args.slave, label_prefix="  "):
                    found += 1
    finally:
        client.close()

    print(f"Done. {found} successful read(s). Verify values against the LCP display before use.")
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
