# WSL2 + VirtualBox VM Server Monitoring Console

A zero-framework, three-tier Linux server monitoring system built with Python 3 standard library and vanilla HTML/CSS/JS.

---

## Architecture

```text
+-----------------------------------+
| Browser (Vanilla HTML / CSS / JS) |
|  5-tab UI + Canvas 2D chart       |
+-----------------+-----------------+
                  | HTTP (port 8080)
                  v
+-----------------------------------+
| WSL2 Ubuntu-22.04                 |
|  backend/app.py (http.server)     |
|  backend/collector.py (/proc, ps) |
|  backend/db.py (VMDatabaseBridge) |
|  Background loop: snapshot + TCP  |
|  probes every N sec + fallback    |
+-----------------+-----------------+
                  | TCP JSON-lines RPC (port 3306, HMAC auth)
                  v
+-----------------------------------+
| VirtualBox Ubuntu Server VM       |
|  database/vm_db_daemon.py         |
|  SQLite3 (~/os_monitor.sqlite3)   |
|  Retention pruning + alert rules  |
+-----------------------------------+
```

- **Offline resilience**: If the VirtualBox VM is powered off, unreachable, or authentication fails, `VMDatabaseBridge` automatically buffers snapshots, alerts, and checks in WSL memory (`Local Fallback Buffer`) without crashing the UI.
- **Zero third-party dependencies**: Uses Python 3 standard library (`http.server`, `socketserver`, `sqlite3`, `hmac`, `threading`) and vanilla browser APIs (`fetch`, `<canvas>`). `database/schema.sql` and `database/vm_mysql_setup.sh` are marked **UNUSED / LEGACY**.

### Project Layout

- `backend/` — `app.py` (HTTP server + background collector), `collector.py` (`/proc` telemetry), `db.py` (VM TCP bridge, health checks, offline fallback), `requirements.txt`.
- `database/` — `vm_db_daemon.py` (SQLite3 TCP JSON-lines RPC daemon).
- `frontend/` — `index.html`, `app.js`, `styles.css`.
- `scripts/` — `connect_vm_db.ps1`, `start_wsl_app.sh`, `start_all.ps1`.
- `DESIGN.md` — Visual system, contrast tokens, typography, and panel state guidelines.

---

## Configuration (`.env`)

Create `.env` from `.env.example` (never commit `.env` — it is excluded by `.gitignore`) and set matching credentials in both the WSL project root and the VirtualBox VM (`~/.env` or exported env vars):

```bash
cp .env.example .env
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_HOST` | `0.0.0.0` | Bind address for `backend/app.py` |
| `APP_PORT` | `8080` | HTTP port for the dashboard |
| `DB_HOST` | `192.168.56.1` | Host IP reaching VirtualBox port `3306` |
| `DB_PORT` | `3306` | TCP port for `database/vm_db_daemon.py` |
| `DB_USER` | *(required)* | RPC username verified by the VM daemon |
| `DB_PASSWORD` | *(required)* | RPC password verified by the VM daemon (`hmac.compare_digest`) |
| `DB_NAME` | `os_monitor` | Logical database name verified by the VM daemon |
| `COLLECT_INTERVAL_SECONDS` | `30` | Background snapshot + health-check interval |
| `RETENTION_DAYS` | `7` | Automatically prune snapshots older than N days |
| `ALERT_COOLDOWN_SECONDS` | `300` | Suppress duplicate alerts per server/metric for N seconds |

---

## End-to-End Startup

### Option 1: Single-Command Launcher (PowerShell)

From the project directory in Windows PowerShell:

```powershell
# Boots VirtualBox VM, deploys & starts vm_db_daemon.py over SSH, then starts WSL2 dashboard
powershell -ExecutionPolicy Bypass -File .\scripts\start_all.ps1 -VmUser <your_vm_username>
```

Useful flags:
- Without `-VmUser`: boots the VM and configures NAT rules, checks port `3306`, then starts WSL2.
- `-SkipVm`: skips VirtualBox and starts the WSL2 dashboard immediately in `Local Fallback Buffer` mode.

### Option 2: Manual Step-by-Step Startup

1. **Boot the VirtualBox VM & configure NAT port forwarding (`3306` and `2222`)** in Windows PowerShell:
   ```powershell
   cd "C:\Users\cody\OneDrive\Desktop\OS PROJECT"
   powershell -ExecutionPolicy Bypass -File .\scripts\connect_vm_db.ps1
   ```
2. **Deploy and start the SQLite RPC daemon inside the Ubuntu Server VM**:
   ```powershell
   scp -P 2222 .\database\vm_db_daemon.py .\.env <your_vm_username>@127.0.0.1:~/
   ssh -p 2222 <your_vm_username>@127.0.0.1 "nohup python3 ~/vm_db_daemon.py > ~/vm_db_daemon.log 2>&1 < /dev/null &"
   ```
   *(Or log directly into the VirtualBox VM console, ensure `~/.env` has `DB_USER` / `DB_PASSWORD` / `DB_NAME`, and run `python3 ~/vm_db_daemon.py`.)*
3. **Start the WSL2 web server** in `Ubuntu-22.04`:
   ```powershell
   wsl -d Ubuntu-22.04 -- bash -c "cd '/mnt/c/Users/cody/OneDrive/Desktop/OS PROJECT' && bash scripts/start_wsl_app.sh"
   ```
4. **Open the dashboard**: browse to `http://localhost:8080`.

---

## Manual Test Checklist

- [ ] **Background collection**: Start with `COLLECT_INTERVAL_SECONDS=5 bash scripts/start_wsl_app.sh`, wait ~15s without clicking any buttons, and verify new rows appear in **History** and on the **Overview** chart.
- [ ] **Time-range filtering**: Switch the Range dropdown (`Last 15 min` / `Last 1 hour` / `Last 24 hours`) on either the **Overview** chart or **History** tab and confirm both update together from stored DB rows.
- [ ] **Retention pruning**: Run the daemon with `RETENTION_DAYS=7` (or a smaller test value) and confirm snapshots older than the cutoff are deleted on startup and `insert`.
- [ ] **Alert rules, cooldown & recovery**: In **Alerts**, lower the RAM threshold below current usage and save; confirm one `WARN`/`CRITICAL` alert fires (not repeated on consecutive cycles). Raise the threshold back above current usage and confirm the alert auto-resolves with a green **Recovered** badge.
- [ ] **Test alert & manual ack**: Click **Create Sample Alert**, then click **Mark Resolved** and confirm the unacknowledged badge count drops.
- [ ] **Service port probes & down alerts**: Start a temporary listener (`python3 -m http.server 19000`), add `127.0.0.1:19000` in **Service & Port Checks**, wait 1 cycle (`OPEN / OK` + real `ms`), stop the listener, wait 1 cycle (`UNREACHABLE` + `CRITICAL` alert in **Alerts**), then restart it to verify auto-recovery.
- [ ] **Honest server status**: Add an unreachable IP (e.g., `192.0.2.99`) in **Monitored Servers**; confirm it displays `UNCHECKED` / `Never` / `--` CPU & RAM before its first probe, and `OFFLINE` / `Never` / `--` after — never invented metrics.
- [ ] **Authentication enforcement**: In **History → Advanced VM Database Connection Settings**, submit a wrong password and confirm `Network Port 3306: OPEN (Reachable)`, `Database Login: NOT LOGGED IN`, and `Access denied`. Re-enter the real password to reconnect (`VM SQLite DB Connected`).
- [ ] **Offline fallback**: Power off the VM (or launch with `-SkipVm`) and verify the dashboard continues collecting, alerting, and rendering in `Local Fallback Buffer` mode.
