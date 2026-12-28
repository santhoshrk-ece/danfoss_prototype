# Bench bring-up and acceptance tests

This is the physical commissioning checklist for the Danfoss FC-302 5.5 kW drive
(`FC-302P5K5T5E20H2BGXXXXSXXXXAXBXCXXXXDX`, P/N 131B0071, 3x380-500 V, 13 A rated
output). Work through it in order. Do not trust a cloud value until it has been
compared with the drive's LCP display or a reference instrument.

Current phase: **sensors-only physical telemetry** (DS18B20 + MPU6050) on a
Raspberry Pi 3 Model B V1.2, using `edge/pi3-sensors-only.json`. Modbus sections
below apply once the isolated USB-RS485 adapter is available.

> **Safety first.** Wiring the drive terminals requires the drive to be powered
> down and the DC link discharged. Use lockout/tagout, wait the time stated in the
> drive manual, and measure the DC link before touching terminals. The RS-485
> interface and sensors are SELV; keep them separated from motor cables and mains.
> This prototype is not a protection or safety function.

---

## 1. Bill of materials

| Item | Notes |
| --- | --- |
| Raspberry Pi 3 Model B V1.2 (1 GB) | Verified; Pi 4B also works (same 40-pin GPIO) |
| microSD 16 GB+ (A1/A2) | Use a good card; the outbox writes continuously |
| Official Pi power supply | Undervoltage causes serial/I2C dropouts |
| USB-RS485 adapter | Prefer an **isolated** FTDI/CH340 adapter |
| Or RS485 HAT | Waveshare RS485 CAN HAT or similar, with 120 ohm termination |
| DS18B20 waterproof probe | 3-wire, 1 m or longer |
| 4.7 kOhm resistor | Pull-up from DQ to 3.3 V |
| MPU6050 module (GY-521) | 3.3 V logic, I2C address 0x68 with AD0 to GND |
| Shielded twisted pair | For A/B; 120 ohm terminators at both bus ends |
| Small enclosure / DIN rail | Keep the Pi away from mains and motor cables |
| Mounting compound | Epoxy/cyanoacrylate + metal bracket for the MPU6050 |
| Optional UPS | Keeps the Pi alive through short mains dips |

## 2. Wiring

### 2.1 RS-485 to the drive

Danfoss FC 301/302 terminals:

| Drive terminal | Signal | Adapter |
| --- | --- | --- |
| 61 | COM (signal common) | GND / COM |
| 68 | RS-485 + | A / D+ |
| 69 | RS-485 - | B / D- |

- Use one shielded twisted pair for 68/69 and a third conductor for 61.
- Fit **120 ohm** termination at both physical ends of the bus (drive end and
  adapter end). Many USB adapters have a switch or solder jumper.
- Connect the shield to protective earth at **one** end only.
- Keep the cable away from motor cables; cross at 90 degrees where unavoidable.
- Do not connect the adapter's ground to mains earth through two paths. An
  isolated adapter avoids ground-loop problems.

### 2.2 DS18B20

| DS18B20 | Raspberry Pi |
| --- | --- |
| VDD (red) | 3.3 V, physical pin 1 |
| GND (black) | GND, physical pin 6 |
| DQ (yellow) | GPIO4, physical pin 7 |

Fit a **4.7 kOhm** resistor between DQ and 3.3 V. Use 3-wire (not parasitic) power.
Enable 1-Wire with `sudo raspi-config nonint do_onewire 0` and reboot. Confirm:

```bash
ls /sys/bus/w1/devices/
cat /sys/bus/w1/devices/28-*/w1_slave
```

The first line must end in `YES` (CRC OK) and the second contains `t=...`.

### 2.3 MPU6050

| MPU6050 | Raspberry Pi |
| --- | --- |
| VCC | 3.3 V, physical pin 1 |
| GND | GND, physical pin 9 |
| SDA | GPIO2 / SDA, physical pin 3 |
| SCL | GPIO3 / SCL, physical pin 5 |
| AD0 | GND (address 0x68) |
| INT | not connected |

Enable I2C and check:

```bash
sudo apt install -y i2c-tools
i2cdetect -y 1     # expect 68
```

Mount the module **rigidly** to the motor or drive enclosure with a thin, hard
coupling (epoxy or a metal stud). Foam or a loose zip tie adds a mechanical
resonance and ruins the spectrum. Align one axis radially and one axially if you
want to compare directions later. Record the orientation in the site notes.

### 2.4 Sensors-only Pi 3 deployment (current phase)

Verified hardware: Raspberry Pi 3 Model B V1.2, DS18B20 `28-00000079e5b7` on
GPIO4, MPU6050 at I2C 0x68. The gateway runs with `simulation: false` and **no**
`modbus` block, so it uploads `PHYSICAL` temperature and vibration data while
leaving drive electrical fields and `run_state` absent until the RS-485 adapter
is wired.

On the Pi, as root:

```bash
sudo apt install -y python3-venv python3-pip i2c-tools
sudo raspi-config nonint do_i2c 0
sudo raspi-config nonint do_onewire 0
sudo reboot

ls /sys/bus/w1/devices/            # expect 28-00000079e5b7
i2cdetect -y 1                     # expect 68

sudo useradd --system --home /var/lib/fc301-gateway --shell /usr/sbin/nologin fc301gw
sudo usermod -aG dialout,i2c fc301gw
sudo mkdir -p /opt/fc301-gateway /etc/fc301-gateway /var/lib/fc301-gateway
sudo chown -R fc301gw:fc301gw /var/lib/fc301-gateway
sudo cp -r edge/* /opt/fc301-gateway/
sudo python3 -m venv /opt/fc301-gateway/venv
sudo /opt/fc301-gateway/venv/bin/pip install -r /opt/fc301-gateway/requirements.txt
sudo /opt/fc301-gateway/venv/bin/pip install -r /opt/fc301-gateway/requirements-sensors.txt
sudo cp /opt/fc301-gateway/pi3-sensors-only.json /etc/fc301-gateway/config.json
sudo cp /opt/fc301-gateway/fc301-gateway.service /opt/fc301-gateway/fc301-vibration.service /etc/systemd/system/

# Secret lives only on the Pi, never in the repo (mode 600):
sudo install -m 600 -o fc301gw -g fc301gw /dev/null /etc/fc301-gateway/gateway.env
sudo bash -c 'echo "FC301_GATEWAY_TOKEN=<gateway-token>" > /etc/fc301-gateway/gateway.env'

sudo systemctl daemon-reload
sudo systemctl enable --now fc301-vibration.service fc301-gateway.service
```

Substitute the real gateway token in `gateway.env`. Before enabling the services,
check the sensor payload and token with:

```bash
set -a; . /etc/fc301-gateway/gateway.env; set +a
sudo -E /opt/fc301-gateway/venv/bin/python /opt/fc301-gateway/gateway.py --config /etc/fc301-gateway/config.json --once
```

Then enable the services and verify delivery with `journalctl -u fc301-gateway -f`
and the outbox depth check in section 7.

## 3. Drive configuration

Set these from the LCP (or VLT Motion Control Tool / MyDrive). The drive must be
stopped while changing 8-3x parameters.

| Parameter | Value | Meaning |
| --- | --- | --- |
| P8-30 | Modbus RTU | Protocol |
| P8-31 | 1 | Modbus slave address |
| P8-32 | 9600 | Baud rate |
| P8-33 | Even | Parity |
| P8-34 | 1 | Stop bits |

Power-cycle the drive after changing P8-30 if it does not take effect. The
gateway config uses the same values. For read-only monitoring you do **not** need
to hand control to the bus.

## 4. Verify register addresses and scales

The planned readouts use Danfoss parameter numbers x 10:

| Signal | Parameter | Address | Kind | Expected scale |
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

Procedure:

0. Stop `fc301-gateway` before probing so two processes do not share `/dev/ttyUSB0`:

   ```bash
   sudo systemctl stop fc301-gateway.service
   ```

1. Probe the standard readouts in one pass (tests `address` and `address - 1` as
   both `uint16` and `uint32`, and prints exception codes):

   ```bash
   sudo -u fc301gw /opt/fc301-gateway/venv/bin/python \
     /opt/fc301-gateway/tools/modbus_probe.py --port /dev/ttyUSB0 --both
   ```

2. If `NO RESPONSE` / timeouts appear instead of `code=2` (illegal data address),
   check wiring (61 COM, 68 D+, 69 D−, or swapped A/B polarity), 120 ohm termination,
   slave id, and baud/parity (`--baud`, `--parity`, `--stopbits`, `--slave`).
   `code=2` on `address` and a valid read on `address - 1` means the drive uses
   0-based holding-register addresses (`parameter * 10 - 1`). Always use the
   `uint16` vs `uint32` size that matches the LCP display (reading only one half of
   a 32-bit value gives wrong results).
3. Run at 10, 25 and 50 Hz. At each speed compare frequency, current, voltage,
   power and speed with the LCP. Record raw register value and scale.
4. Decode the alarm/warning words with `--count 2 --kind uint32` while the drive is
   healthy; both should be 0. Trigger a harmless warning (for example a
   disconnected sensor) only if it is safe and approved.
5. Update `edge/config.example.json` (and the deployed
   `/etc/fc301-gateway/config.json`) with the verified addresses and scales.

If the drive is an FC 301 rather than an FC 302, most 16-xx readouts are still
present, but confirm each one. Some options depend on the installed firmware.

## 5. Sensor acceptance tests

### 5.1 DS18B20

- Compare with a reference thermometer at room temperature; agreement within
  +/-0.5 degC is reasonable for this sensor class.
- Warm the probe in your hand: the reading must rise smoothly and return.
- A CRC failure (`YES` missing) usually means the pull-up is missing or the cable
  is too long/noisy. Keep the 3-wire wiring and add a short twisted pair.

### 5.2 MPU6050 at rest

```bash
python3 edge/sensors/mpu6050_features.py --once 5 --print --out /tmp/condition.json
```

- The module must be stationary and on a rigid surface.
- RMS should be small (order 0.001-0.01 g). A large value means the board is
  vibrating, loose, or the accelerometer range is wrong.
- Tap the mounting surface: crest factor and RMS must jump, then settle.

### 5.3 Running-speed check

1. Run the motor at rated speed (50 Hz for a 4-pole machine, ~1470 rpm loaded).
2. Capture several windows:
   `python3 edge/sensors/mpu6050_features.py --once 10 --print --out /tmp/condition.json`
3. The dominant frequency should be close to the mechanical 1x:
   - 4-pole, 50 Hz: ~24.5-25 Hz
   - 2-pole, 50 Hz: ~49-50 Hz
   Confirm the pole count on the motor nameplate.
4. If the dominant peak is at 50/100 Hz instead, the mounting or the machine has a
   strong electrical/2x component; record it and investigate.
5. Keep the target sample rate at 1000 Hz with DLPF 184 Hz. If the loop cannot keep
   up, the daemon reports the real rate in `vibration_sample_rate_hz`; a rate below
   ~600 Hz makes the 250 Hz band unreliable. Lower the band to 150 Hz or reduce
   the window if needed.

The MPU6050 cannot see bearing fault frequencies (1-10 kHz). Use it for imbalance,
misalignment, looseness and gross change trends only.

## 6. Baseline capture and thresholds

Run the machine through a normal load cycle for at least 30-60 minutes with the
gateway running. Then, for each signal:

1. Export the last 24 hours (`/api/v1/drives/{id}/trends` or SQL).
2. Compute the median and the median absolute deviation (MAD) for steady-state
   operation.
3. Set a warning at roughly `median + 4 x 1.4826 x MAD` (or an approved
   engineering limit, whichever is lower).
4. Set critical at the approved equipment limit, not simply 1.5x warning.

Update both places:

- `rules.py` (cloud limits used for incidents and the health score)
- `edge/config.example.json` / `/etc/fc301-gateway/config.json` `local_limits`
  (local indication only)

Record the date, load, drive speed and values used in the site log. Example
starting points for the 5.5 kW FC-302 machine (replace after the baseline):

| Signal | Warning | Critical | Basis |
| --- | --- | --- | --- |
| Output current | 13.0 A | 14.0 A | Provisional drive-side limit from 13 A rated output; tighten to motor FLA once known |
| Motor housing temp | 80 degC | 90 degC | Housing, not winding |
| Heatsink temp | 80 degC | 90 degC | Drive trips near 100 degC |
| Vibration velocity | 4.5 mm/s | 7.1 mm/s | Illustrative ISO 10816 class I |
| Vibration acceleration | 0.10 g | 0.20 g | Separate trend; mm/s equivalent depends on frequency |

## 7. End-to-end tests

| Test | Steps | Pass condition |
| --- | --- | --- |
| Auth reject | POST with wrong `X-Gateway-Token` | HTTP 401 |
| Idempotency | Upload the same `message_id` twice | Second response `duplicate: true`, one row |
| Offline queue | Unplug Ethernet for 2 min, then reconnect | Queue depth grows then returns to 0, no gaps |
| Stale detection | Stop the gateway for > `STALE_AFTER_SECONDS` | Dashboard marks the drive `STALE` |
| Retention | Call `/api/v1/system/prune` with the token | Old rows deleted, response reports count |
| Dashboard auth | Set `DASHBOARD_USER`/`DASHBOARD_PASSWORD` | Browser prompts; `/api/health` stays open |
| 24-hour soak | Leave running | Queue depth 0, no memory growth, Supabase usage small |

Queue depth on the Pi:

```bash
sudo -u fc301gw sqlite3 /var/lib/fc301-gateway/outbox.db "SELECT COUNT(*) FROM outgoing;"
```

## 8. Commissioning checklist

- [ ] DS18B20 + MPU6050 phase: cloud shows `PHYSICAL` with fresh sensor values
- [ ] Drive terminals 61/68/69 wired, shielded, 120 ohm at both ends
- [ ] P8-30..P8-34 set and verified after a power cycle
- [ ] Register addresses and scales verified at 0/10/25/50 Hz against the LCP
- [ ] DS18B20 CRC `YES`, reading compared with a reference
- [ ] MPU6050 detected at 0x68, rigidly mounted, orientation recorded
- [ ] Running-speed FFT peak matches the expected 1x
- [ ] Local limits and cloud rules replaced with approved values
- [ ] Gateway service enabled and surviving a reboot
- [ ] Vibration service enabled and `condition.json` fresh
- [ ] Cloud shows `PHYSICAL`, fresh `last_seen`, no `SIM` tag
- [ ] Offline queue and token rejection tested
- [ ] 24-hour soak completed
- [ ] Site log records baseline date, load, thresholds and who approved them
