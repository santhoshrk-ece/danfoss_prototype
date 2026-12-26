# Deploy DriveWatch to Render + Supabase

This runbook assumes a GitHub account, a Supabase account and a Render account.
Everything below fits the free plans. Total time is about 30-45 minutes, most of it
waiting for the first deploy.

The cloud side needs no VPS, Docker or reverse proxy: Render terminates HTTPS, and
Supabase stores the data.

---

## 1. Create the Supabase database

1. Sign in at <https://supabase.com> and create a project.
   - Region: closest to the drive (for Denmark, `eu-central-1` / Frankfurt).
   - Save the database password somewhere safe; it is shown only at creation.
2. Wait until the project reports **Healthy**.
3. Open **Project Settings -> Database -> Connection string** and choose
   **Transaction pooler** (port `6543`). It looks like:

   ```
   postgresql://postgres.abcdefghijklm:[YOUR-PASSWORD]@aws-0-eu-central-1.pooler.supabase.com:6543/postgres
   ```

4. Build the final URL:
   - Replace `[YOUR-PASSWORD]` with the real password (URL-encode special characters).
   - Append `?sslmode=require`.
   - Remove `?pgbouncer=true` if the dashboard added it; psycopg rejects that
     parameter.

   ```
   postgresql://postgres.abcdefghijklm:secret@aws-0-eu-central-1.pooler.supabase.com:6543/postgres?sslmode=require
   ```

   Use the **transaction pooler**, not the direct `db.<ref>.supabase.co` host: the
   direct host is IPv6-only for new projects and Render may not reach it. The app
   disables prepared statements, so the transaction pooler works.

5. Optional: run `schema.sql` in the Supabase **SQL Editor**. The app also applies
   it automatically on first boot, so this is only useful if you want to inspect
   the tables before deploying.

> Keep the database password and the gateway token out of GitHub. `.env` is
> ignored by `.gitignore`.

## 2. Generate the gateway token

The Pi must authenticate every physical upload. Generate a long random value:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

or on Linux/macOS:

```bash
openssl rand -base64 48
```

Store it in a password manager. You will paste the same value into Render and into
the Pi's `/etc/fc301-gateway/gateway.env`.

## 3. Push the repository to GitHub

From `C:\Users\lenovo\Documents\open code\danfoss_oc`:

```powershell
git init
git add .
git commit -m "DriveWatch: Danfoss drive monitoring prototype"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

Check that `.env`, `data/` and `*.db` are not committed (`git status`).

## 4. Deploy on Render

### Blueprint route (recommended)

1. In Render, choose **New -> Blueprint**.
2. Connect the GitHub repository. Render reads `render.yaml`.
3. Set the secret environment variables when prompted:

   | Variable | Value |
   | --- | --- |
   | `DATABASE_URL` | The Supabase transaction-pooler URL from step 1 |
   | `GATEWAY_INGEST_TOKEN` | The token from step 2 |
   | `DASHBOARD_USER` | Optional dashboard username |
   | `DASHBOARD_PASSWORD` | Optional dashboard password |

   Leave the notification variables empty unless you want alerts.
4. Apply and wait for the first build. The service runs:

   ```
   uvicorn app:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'
   ```

5. Open `https://<service>.onrender.com/api/health`. Expect
   `{"status":"ok","database":"postgres",...}`.

### Manual route (if the blueprint is rejected)

Create **New -> Web Service** with:

- Runtime: Python 3
- Build command: `pip install --upgrade pip && pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'`
- Health check path: `/api/health`
- Plan: Free
- Environment variables: the same table as above, plus `PYTHON_VERSION=3.12.6`,
  `DEMO_SEED=true`, `STALE_AFTER_SECONDS=60`, `RETENTION_DAYS=30`.

## 5. First-boot checks

1. Open the dashboard URL. With `DEMO_SEED=true` you should see three drives tagged
   `SIM`, a health score and a 12-hour trend.
2. Run the smoke test against Render:

   ```powershell
   python tools\smoke_test.py --base-url https://<service>.onrender.com --token "<gateway-token>" --auth "user:password"
   ```

   Omit `--auth` if dashboard auth is disabled. Add `--physical` if you want the
   test message stored with `source=physical` (it will then appear without the
   `SIM` tag, so remove it afterwards).
3. Check retention:

   ```powershell
   curl.exe https://<service>.onrender.com/api/v1/system/retention
   ```

4. Optional: set `DASHBOARD_USER` / `DASHBOARD_PASSWORD` if you have not already.
   Every path except `/api/health` and ingestion then requires HTTP Basic auth.

> Free Render services sleep after ~15 minutes without traffic. The first request
> afterwards can take 30-60 s. This is expected and is why the dashboard is not a
> protection function.

## 6. Prepare the Raspberry Pi

Use Raspberry Pi OS Lite (64-bit, Bookworm) and a 16 GB+ card. Verified on a
Raspberry Pi 3 Model B V1.2 (1 GB); a Pi 4 also works.

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3-venv python3-pip git sqlite3
sudo raspi-config nonint do_i2c 0      # enable I2C
sudo raspi-config nonint do_onewire 0  # enable 1-Wire on GPIO4
sudo reboot
```

After reboot:

```bash
# 1-Wire sensor present?
ls /sys/bus/w1/devices/
# I2C sensor present at 0x68?
sudo apt install -y i2c-tools
i2cdetect -y 1
```

Then install the gateway:

```bash
sudo useradd --system --home /var/lib/fc301-gateway --shell /usr/sbin/nologin fc301gw
sudo usermod -aG dialout,i2c fc301gw
sudo mkdir -p /opt/fc301-gateway /etc/fc301-gateway /var/lib/fc301-gateway
sudo chown -R fc301gw:fc301gw /var/lib/fc301-gateway

# copy the repository (git clone or scp); then:
sudo cp -r edge/* /opt/fc301-gateway/
sudo python3 -m venv /opt/fc301-gateway/venv
sudo /opt/fc301-gateway/venv/bin/pip install -r /opt/fc301-gateway/requirements.txt
sudo /opt/fc301-gateway/venv/bin/pip install -r /opt/fc301-gateway/requirements-sensors.txt

# Sensors-only phase (no RS-485 adapter yet): copy the ready-made Pi 3 config.
sudo cp /opt/fc301-gateway/pi3-sensors-only.json /etc/fc301-gateway/config.json
# Full phase (after wiring RS-485): use config.example.json instead.
# sudo cp /opt/fc301-gateway/config.example.json /etc/fc301-gateway/config.json
sudo nano /etc/fc301-gateway/config.json
```

Edit `config.json`:

- `gateway_id`, `site_id`, `drive_id` - your identifiers.
- `cloud.ingest_url` - `https://<service>.onrender.com/api/v1/ingest/telemetry`.
- `modbus.port` - `/dev/ttyUSB0` for a USB adapter, `/dev/ttyAMA0` for a HAT.
- `sensors.ds18b20_device` - the real `28-...` path from step 6.
- `sensors.condition_file` - `/var/lib/fc301-gateway/condition.json`.
- Register addresses/scales - only after verification (see
  `docs/BENCH_BRINGUP.md`).

Create the token file:

```bash
sudo tee /etc/fc301-gateway/gateway.env >/dev/null <<'EOF'
FC301_GATEWAY_TOKEN=PASTE_THE_TOKEN_HERE
EOF
sudo chown root:fc301gw /etc/fc301-gateway/gateway.env
sudo chmod 640 /etc/fc301-gateway/gateway.env
```

Install the two services:

```bash
sudo cp /opt/fc301-gateway/fc301-gateway.service /etc/systemd/system/
sudo cp /opt/fc301-gateway/fc301-vibration.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fc301-vibration.service
sudo systemctl enable --now fc301-gateway.service
```

Check:

```bash
systemctl status fc301-gateway --no-pager
journalctl -u fc301-gateway -f
journalctl -u fc301-vibration -f
```

A healthy gateway logs `Delivered 1 message(s); queue depth 0` every 5 seconds.
If it logs `Cloud delivery deferred`, the queue keeps growing safely until the
network or token is fixed.

## 7. Verify end to end

1. The dashboard should show the real drive ID with `source=PHYSICAL` (no `SIM`
   tag) and a fresh `last_seen`.
2. On the Pi, read the outbox depth while the cloud is unreachable (optional test):
   stop the network, wait a minute, bring it back. The dashboard `observed_at`
   values should replay without gaps.
3. Confirm that a tampered token is rejected:

   ```powershell
   curl.exe -i -X POST https://<service>.onrender.com/api/v1/ingest/telemetry -H "Content-Type: application/json" -H "X-Gateway-Token: wrong" -d '{"message_id":"test-12345678","observed_at":"2026-01-01T00:00:00Z","site_id":"x","drive_id":"x","gateway_id":"x","source":"physical","measurements":{"speed_rpm":{"value":1}}}'
   ```

   Expect `401`.

## 8. Operations

- **Logs**: Render dashboard -> service -> Logs; `journalctl` on the Pi.
- **Token rotation**: change `GATEWAY_INGEST_TOKEN` in Render, update
  `/etc/fc301-gateway/gateway.env`, then `sudo systemctl restart fc301-gateway`.
- **Retention**: `RETENTION_DAYS=30` deletes old telemetry hourly (and on boot).
  You can trigger it manually:
  `curl.exe -X POST -H "X-Gateway-Token: $TOKEN" https://<service>.onrender.com/api/v1/system/prune`
- **Backup**: Supabase free has no automatic backups. For a demo, export
  periodically with `pg_dump "$DATABASE_URL" -f backup.sql` (use the session
  pooler or direct connection for dumps).
- **Supabase paused**: free projects pause after ~7 days without activity. A
  running gateway normally prevents this. If paused, restore from the Supabase
  dashboard and the gateway retries automatically.
- **Deleting test data**:

  ```sql
  DELETE FROM telemetry WHERE drive_id = 'FC301-SMOKE-01';
  DELETE FROM events WHERE drive_id = 'FC301-SMOKE-01';
  ```

## 9. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Render build fails on `psycopg[binary]` | Set `PYTHON_VERSION=3.12.6`; binary wheels exist for 3.12 |
| `database: sqlite` in `/api/health` | `DATABASE_URL` is empty or not a `postgresql://` URL |
| `prepared statement "..." does not exist` | Wrong pooler mode; use transaction pooler (6543) and remove `?pgbouncer=true` |
| `password authentication failed` | Password not URL-encoded, or project paused |
| `SSL connection is required` | Add `?sslmode=require` |
| Dashboard asks for a password unexpectedly | `DASHBOARD_USER`/`DASHBOARD_PASSWORD` are set; use them or clear both |
| Gateway logs `Missing gateway secret` | `gateway.env` not loaded or variable name differs from `token_env` |
| Gateway logs `Cannot open configured RS-485 port` | Wrong device, missing `dialout` group, or adapter not seated |
| Gateway logs `All Modbus reads failed` | Wiring, slave ID, parity/baud, or register address wrong; run `modbus_probe.py` |
| Drive is `STALE` on the dashboard | Gateway stopped, network down, or Render asleep; check `systemctl` and logs |
| `429`/timeouts from Supabase | Free-tier connection limits; keep one Render instance and one gateway |
