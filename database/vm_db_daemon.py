#!/usr/bin/env python3
"""SQLite-backed TCP JSON-RPC Database & Telemetry Daemon running inside the VirtualBox VM on port 3306."""

import hmac
import json
import math
import os
import platform
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def load_env_file(filepath: str) -> None:
    if not os.path.exists(filepath):
        return
    try:
        with open(filepath, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_env_file(os.path.join(os.path.dirname(_SCRIPT_DIR), ".env"))
load_env_file(os.path.join(os.getcwd(), ".env"))
load_env_file(os.path.expanduser("~/.env"))

DB_FILE = os.path.expanduser(os.environ.get("VM_DB_FILE", "~/os_monitor.sqlite3"))
DAEMON_LOG_FILE = os.path.expanduser(os.environ.get("VM_DAEMON_LOG", "~/vm_db_daemon.log"))

_TELEMETRY_LOCK = threading.Lock()
_PREV_CPU_ALL: Optional[List[int]] = None
_PREV_CPU_CORES: Dict[str, List[int]] = {}
_PREV_NET_BYTES: Optional[Tuple[int, int]] = None
_PREV_NET_TS: Optional[float] = None


def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def verify_credentials(req: dict) -> Tuple[bool, str]:
    expected_user = os.environ.get("DB_USER", "").strip()
    expected_pass = os.environ.get("DB_PASSWORD", "")
    expected_db = os.environ.get("DB_NAME", "os_monitor").strip()
    if not expected_user or not expected_pass:
        return False, "Server DB_USER/DB_PASSWORD not configured"

    req_user = str(req.get("user") or "")
    req_pass = str(req.get("password") or "")
    req_db = str(req.get("database") or "")
    ok = (
        hmac.compare_digest(req_user, expected_user)
        and hmac.compare_digest(req_pass, expected_pass)
        and hmac.compare_digest(req_db, expected_db)
    )
    if not ok:
        return False, "Access denied"
    return True, ""


def get_retention_days(override=None) -> int:
    raw = override if override is not None else os.environ.get("RETENTION_DAYS", "7")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 7


def get_cooldown_seconds(override=None) -> int:
    raw = override if override is not None else os.environ.get("ALERT_COOLDOWN_SECONDS", "300")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 300


def _severity_rank(sev: str) -> int:
    s = (sev or "").upper()
    if s == "CRITICAL":
        return 2
    if s in ("WARN", "WARNING"):
        return 1
    return 0


# ---- VM LOCAL TELEMETRY COLLECTOR (/proc + ps) ----

def _read_proc_stat() -> Tuple[List[int], Dict[str, List[int]]]:
    overall: List[int] = []
    cores: Dict[str, List[int]] = {}
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("cpu "):
                    overall = [int(x) for x in line.strip().split()[1:]]
                elif line.startswith("cpu"):
                    parts = line.strip().split()
                    if parts[0][3:].isdigit():
                        cores[parts[0]] = [int(x) for x in parts[1:]]
                else:
                    break
    except OSError:
        pass
    return overall, cores


def _calc_cpu_delta(prev: List[int], curr: List[int]) -> float:
    if not prev or not curr or len(prev) < 4 or len(curr) < 4:
        return 0.0
    idle_prev = prev[3] + (prev[4] if len(prev) > 4 else 0)
    idle_curr = curr[3] + (curr[4] if len(curr) > 4 else 0)
    total_diff = sum(curr) - sum(prev)
    idle_diff = idle_curr - idle_prev
    if total_diff <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1.0 - idle_diff / total_diff) * 100.0)), 1)


def collect_vm_snapshot() -> Dict[str, Any]:
    global _PREV_CPU_ALL, _PREV_CPU_CORES, _PREV_NET_BYTES, _PREV_NET_TS
    with _TELEMETRY_LOCK:
        overall, cores = _read_proc_stat()
        if _PREV_CPU_ALL is None and overall:
            _PREV_CPU_ALL = overall
            _PREV_CPU_CORES = cores
            time.sleep(0.08)
            overall, cores = _read_proc_stat()

        cpu_pct = _calc_cpu_delta(_PREV_CPU_ALL or [], overall)
        per_core: List[float] = []
        for cname in sorted(cores.keys(), key=lambda c: int(c[3:])):
            per_core.append(_calc_cpu_delta(_PREV_CPU_CORES.get(cname, []), cores[cname]))
        _PREV_CPU_ALL = overall
        _PREV_CPU_CORES = cores

        # Memory
        mem_raw: Dict[str, int] = {}
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        parts = v.strip().split()
                        if parts and parts[0].isdigit():
                            mem_raw[k.strip()] = int(parts[0])
        except OSError:
            pass
        total_kb = mem_raw.get("MemTotal", 0)
        avail_kb = mem_raw.get("MemAvailable", mem_raw.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        swap_total_kb = mem_raw.get("SwapTotal", 0)
        swap_free_kb = mem_raw.get("SwapFree", 0)
        memory = {
            "total_mb": round(total_kb / 1024),
            "used_mb": round(used_kb / 1024),
            "available_mb": round(avail_kb / 1024),
            "percent": round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0,
            "swap_total_mb": round(swap_total_kb / 1024),
            "swap_used_mb": round(max(0, swap_total_kb - swap_free_kb) / 1024),
        }

        # Disks (root + real mounts)
        skip_fs = {
            "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2",
            "pstore", "securityfs", "debugfs", "tracefs", "configfs", "fusectl",
            "mqueue", "hugetlbfs", "autofs", "squashfs", "overlay", "nsfs", "binfmt_misc",
        }
        disks: List[Dict[str, Any]] = []
        seen_mounts = set()
        try:
            with open("/proc/mounts", "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    dev, mnt, fstype = parts[0], parts[1], parts[2]
                    if fstype in skip_fs or mnt in seen_mounts:
                        continue
                    if mnt.startswith(("/proc", "/sys", "/dev", "/run", "/snap")):
                        continue
                    try:
                        usage = shutil.disk_usage(mnt)
                        if usage.total <= 0:
                            continue
                        seen_mounts.add(mnt)
                        disks.append({
                            "mount": mnt,
                            "fs_type": fstype,
                            "device": dev,
                            "total_gb": round(usage.total / (1024 ** 3), 2),
                            "used_gb": round(usage.used / (1024 ** 3), 2),
                            "free_gb": round(usage.free / (1024 ** 3), 2),
                            "percent": round((usage.used / usage.total) * 100.0, 1),
                        })
                    except OSError:
                        continue
        except OSError:
            pass
        root_disk = next((d for d in disks if d["mount"] == "/"), None)
        if root_disk is None:
            try:
                usage = shutil.disk_usage("/")
                root_disk = {
                    "mount": "/",
                    "fs_type": "ext4",
                    "device": "/",
                    "total_gb": round(usage.total / (1024 ** 3), 2),
                    "used_gb": round(usage.used / (1024 ** 3), 2),
                    "free_gb": round(usage.free / (1024 ** 3), 2),
                    "percent": round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0,
                }
                disks.insert(0, root_disk)
            except OSError:
                root_disk = {"mount": "/", "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "percent": 0.0}

        # Network
        rx_total = 0
        tx_total = 0
        interfaces: List[Dict[str, Any]] = []
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as fh:
                for line in fh.readlines()[2:]:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    iface = iface.strip()
                    fields = data.split()
                    if len(fields) >= 9:
                        rx_b = int(fields[0])
                        tx_b = int(fields[8])
                        if iface != "lo":
                            rx_total += rx_b
                            tx_total += tx_b
                        interfaces.append({
                            "interface": iface,
                            "rx_mb": round(rx_b / (1024 * 1024), 2),
                            "tx_mb": round(tx_b / (1024 * 1024), 2),
                        })
        except OSError:
            pass
        now = time.time()
        rx_rate = 0.0
        tx_rate = 0.0
        if _PREV_NET_BYTES is not None and _PREV_NET_TS is not None:
            dt = max(0.001, now - _PREV_NET_TS)
            rx_rate = round(max(0.0, (rx_total - _PREV_NET_BYTES[0]) / 1024.0 / dt), 1)
            tx_rate = round(max(0.0, (tx_total - _PREV_NET_BYTES[1]) / 1024.0 / dt), 1)
        _PREV_NET_BYTES = (rx_total, tx_total)
        _PREV_NET_TS = now

        # Processes
        processes: List[Dict[str, Any]] = []
        try:
            out = subprocess.check_output(
                ["ps", "-eo", "pid,user,%cpu,%mem,rss,stat,comm,args", "--sort=-%cpu"],
                text=True,
                timeout=2,
            )
            for line in out.strip().splitlines()[1:11]:
                parts = line.split(None, 7)
                if len(parts) >= 7:
                    processes.append({
                        "pid": int(parts[0]),
                        "user": parts[1],
                        "cpu": float(parts[2]),
                        "mem": float(parts[3]),
                        "rss_mb": round(int(parts[4]) / 1024.0, 1),
                        "state": parts[5],
                        "command": parts[6],
                        "cmdline": parts[7] if len(parts) > 7 else parts[6],
                    })
        except Exception:
            pass

        # Host summary
        distro = "VirtualBox Linux VM"
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("PRETTY_NAME="):
                        distro = line.split("=", 1)[1].strip().strip('"')
                        break
        except OSError:
            pass
        uptime_sec = 0
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as fh:
                uptime_sec = int(float(fh.readline().split()[0]))
        except OSError:
            pass
        try:
            load_avg = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load_avg = [0.0, 0.0, 0.0]
        ip_addr = "127.0.0.1"
        try:
            out = subprocess.check_output(["hostname", "-I"], text=True, timeout=1).strip()
            if out:
                ip_addr = out.split()[0]
        except Exception:
            pass
        gateway = "10.0.2.2"
        try:
            out = subprocess.check_output(["ip", "route", "show", "default"], text=True, timeout=1).strip()
            parts = out.split()
            if "via" in parts:
                gateway = parts[parts.index("via") + 1]
        except Exception:
            pass

        return {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "host": {
                "hostname": socket.gethostname(),
                "distro": distro,
                "kernel": platform.release(),
                "cpu_cores": os.cpu_count() or 1,
                "uptime_seconds": uptime_sec,
                "load_avg": load_avg,
                "wsl_ip": ip_addr,
                "windows_host_gateway": gateway,
            },
            "cpu_percent": cpu_pct,
            "cpu_per_core": per_core,
            "memory": memory,
            "disk": root_disk,
            "disks": disks[:6],
            "network": {
                "rx_total_mb": round(rx_total / (1024 * 1024), 2),
                "tx_total_mb": round(tx_total / (1024 * 1024), 2),
                "rx_rate_kbps": rx_rate,
                "tx_rate_kbps": tx_rate,
                "interfaces": interfaces,
            },
            "processes": processes,
        }


def get_vm_logs(lines: int = 80) -> List[str]:
    result: List[str] = []
    if os.path.exists(DAEMON_LOG_FILE):
        try:
            with open(DAEMON_LOG_FILE, "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-lines:]
                if tail:
                    result.append(f"=== {DAEMON_LOG_FILE} ===")
                    result.extend(l.rstrip("\r\n") for l in tail)
        except OSError:
            pass
    try:
        out = subprocess.check_output(
            ["journalctl", "-n", str(min(100, max(10, lines))), "--no-pager", "-o", "short-iso"],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
        jlines = [l for l in out.splitlines() if l.strip()]
        if jlines:
            result.append("=== journalctl (recent) ===")
            result.extend(jlines[-lines:])
    except Exception:
        pass
    if not result:
        result.append(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] VM SQLite RPC Daemon running (pid={os.getpid()}, db={DB_FILE})")
    return result[-max(20, lines):]


def signal_vm_process(pid: int) -> Dict[str, Any]:
    protected = {1, os.getpid(), os.getppid()}
    if pid <= 1 or pid in protected:
        return {"ok": False, "error": f"Refused to signal protected PID {pid}"}
    try:
        os.kill(pid, signal.SIGTERM)
        return {"ok": True, "pid": pid, "signal": "SIGTERM"}
    except PermissionError:
        return {"ok": False, "error": f"Permission denied signaling PID {pid}"}
    except ProcessLookupError:
        return {"ok": False, "error": f"Process {pid} no longer exists"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ---- ALERT EVALUATION & RETENTION ----

def evaluate_alert_rules(cur: sqlite3.Cursor, p: dict, cooldown_override=None) -> List[Dict[str, Any]]:
    """Evaluate threshold rules and return newly triggered/recovered alert events for webhook delivery."""
    cur.execute(
        "SELECT cpu_warn, mem_warn, disk_warn, cpu_crit, mem_crit, disk_crit, cooldown_seconds FROM alert_rules WHERE id = 1"
    )
    rule = cur.fetchone()
    if not rule:
        return []

    server_name = p["hostname"]
    # Respect server mute/maintenance flag if hostname matches a muted monitored server
    cur.execute("SELECT muted FROM monitored_servers WHERE hostname = ? LIMIT 1", (server_name,))
    srv_row = cur.fetchone()
    if srv_row and int(srv_row[0] or 0) == 1:
        return []

    cooldown_seconds = int(rule[6]) if rule[6] is not None else get_cooldown_seconds(cooldown_override)
    checks = [
        ("CPU Load", float(p["cpu_percent"]), float(rule[0]), float(rule[3] or min(95.0, float(rule[0]) + 10.0)), "CPU usage"),
        ("Memory Usage", float(p["mem_percent"]), float(rule[1]), float(rule[4] or min(95.0, float(rule[1]) + 10.0)), "Memory usage"),
        ("Disk Usage", float(p["disk_percent"]), float(rule[2]), float(rule[5] or min(95.0, float(rule[2]) + 10.0)), "Disk usage"),
    ]
    events: List[Dict[str, Any]] = []

    for metric_name, val, warn_thr, crit_thr, label in checks:
        crit_eff = max(warn_thr, crit_thr)
        if val >= warn_thr:
            severity = "CRITICAL" if val >= crit_eff else "WARN"
            new_rank = _severity_rank(severity)

            cur.execute(
                """
                SELECT severity FROM alert_events
                WHERE server_name = ? AND metric_name = ?
                  AND acknowledged = 0 AND resolved_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (server_name, metric_name),
            )
            open_row = cur.fetchone()
            if open_row and _severity_rank(open_row[0]) >= new_rank:
                continue

            if cooldown_seconds > 0:
                cur.execute(
                    """
                    SELECT severity FROM alert_events
                    WHERE server_name = ? AND metric_name = ?
                      AND created_at >= datetime('now', ?)
                    ORDER BY id DESC
                    """,
                    (server_name, metric_name, f"-{cooldown_seconds} seconds"),
                )
                if any(_severity_rank(r[0]) >= new_rank for r in cur.fetchall()):
                    continue

            thr_used = crit_eff if severity == "CRITICAL" else warn_thr
            msg = f"{label} {val:.1f}% exceeded {severity.lower()} threshold {thr_used:.1f}%"
            cur.execute(
                "INSERT INTO alert_events (server_name, severity, metric_name, metric_value, message) VALUES (?, ?, ?, ?, ?)",
                (server_name, severity, metric_name, f"{val:.1f}%", msg),
            )
            events.append({
                "event": "alert",
                "server_name": server_name,
                "severity": severity,
                "metric_name": metric_name,
                "metric_value": f"{val:.1f}%",
                "message": msg,
            })
        else:
            cur.execute(
                """
                UPDATE alert_events
                SET acknowledged = 1,
                    auto_resolved = 1,
                    resolved_at = CURRENT_TIMESTAMP,
                    message = message || ' — Recovered (' || ? || '% < ' || ? || '%)'
                WHERE server_name = ? AND metric_name = ?
                  AND acknowledged = 0 AND resolved_at IS NULL
                """,
                (f"{val:.1f}", f"{warn_thr:.1f}", server_name, metric_name),
            )
            if cur.rowcount > 0:
                events.append({
                    "event": "recovered",
                    "server_name": server_name,
                    "severity": "RECOVERED",
                    "metric_name": metric_name,
                    "metric_value": f"{val:.1f}%",
                    "message": f"{label} recovered to {val:.1f}% (below {warn_thr:.1f}%)",
                })
    return events


def prune_old_snapshots(cur: sqlite3.Cursor, days: int) -> int:
    cur.execute(
        "DELETE FROM metric_snapshots WHERE recorded_at < datetime('now', ?)",
        (f"-{max(1, int(days))} days",),
    )
    return cur.rowcount


def _parse_ts(ts_str: Optional[str]) -> Optional[float]:
    if not ts_str:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(ts_str)[:19], fmt).timestamp()
        except ValueError:
            continue
    return None


def _percentile(sorted_vals: List[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _metric_stats(vals: List[float]) -> Dict[str, Any]:
    if not vals:
        return {"min": 0.0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "stddev": 0.0, "current": 0.0}
    sv = sorted(vals)
    n = len(vals)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    return {
        "min": round(sv[0], 2),
        "avg": round(mean, 2),
        "p50": _percentile(sv, 50.0),
        "p95": _percentile(sv, 95.0),
        "p99": _percentile(sv, 99.0),
        "max": round(sv[-1], 2),
        "stddev": round(math.sqrt(var), 2),
        "current": round(vals[-1], 2),
    }


def _linear_forecast(ts_vals: List[Tuple[float, float]], warn_thr: float) -> Dict[str, Any]:
    if not ts_vals:
        return {
            "current": 0.0,
            "warn_thr": warn_thr,
            "headroom": round(warn_thr, 1),
            "slope_per_hour": 0.0,
            "projected_24h": 0.0,
            "hours_to_warn": None,
            "status": "No samples",
        }
    current = ts_vals[-1][1]
    headroom = round(max(0.0, warn_thr - current), 1)
    if len(ts_vals) < 3:
        return {
            "current": round(current, 1),
            "warn_thr": warn_thr,
            "headroom": headroom,
            "slope_per_hour": 0.0,
            "projected_24h": round(current, 1),
            "hours_to_warn": None,
            "status": "Collecting baseline",
        }
    t0 = ts_vals[0][0]
    xs = [(t - t0) / 3600.0 for t, _ in ts_vals]  # hours
    ys = [v for _, v in ts_vals]
    span_h = xs[-1] - xs[0]
    if span_h < 0.01:
        return {
            "current": round(current, 1),
            "warn_thr": warn_thr,
            "headroom": headroom,
            "slope_per_hour": 0.0,
            "projected_24h": round(current, 1),
            "hours_to_warn": None,
            "status": "Stable",
        }
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom if denom > 0 else 0.0
    projected_24h = max(0.0, min(100.0, current + slope * 24.0))
    hours_to_warn = None
    if current >= warn_thr:
        status = "Above warning"
        hours_to_warn = 0.0
    elif slope > 0.05:
        hours_to_warn = round((warn_thr - current) / slope, 1)
        status = f"~{hours_to_warn}h to warn" if hours_to_warn < 720 else "Slow growth"
    elif slope < -0.05:
        status = "Trending down"
    else:
        status = "Stable"
    return {
        "current": round(current, 1),
        "warn_thr": warn_thr,
        "headroom": headroom,
        "slope_per_hour": round(slope, 3),
        "projected_24h": round(projected_24h, 1),
        "hours_to_warn": hours_to_warn,
        "status": status,
    }


def compute_analytics(cur: sqlite3.Cursor, minutes: int = 1440, host_filter: str = "all") -> Dict[str, Any]:
    win_min = max(15, min(1440 * 30, int(minutes or 1440)))
    cur.execute(
        "SELECT DISTINCT hostname FROM metric_snapshots WHERE recorded_at >= datetime('now', ?) ORDER BY hostname ASC",
        (f"-{win_min} minutes",),
    )
    hosts = [r[0] for r in cur.fetchall()]

    if host_filter and host_filter != "all":
        cur.execute(
            """
            SELECT id, hostname, cpu_percent, load_1m, mem_percent, disk_percent, recorded_at
            FROM metric_snapshots
            WHERE recorded_at >= datetime('now', ?) AND hostname = ?
            ORDER BY id ASC
            """,
            (f"-{win_min} minutes", host_filter),
        )
    else:
        cur.execute(
            """
            SELECT id, hostname, cpu_percent, load_1m, mem_percent, disk_percent, recorded_at
            FROM metric_snapshots
            WHERE recorded_at >= datetime('now', ?)
            ORDER BY id ASC
            """,
            (f"-{win_min} minutes",),
        )
    rows = cur.fetchall()

    cur.execute(
        "SELECT cpu_warn, mem_warn, disk_warn, COALESCE(cpu_crit, 90.0), COALESCE(mem_crit, 92.0), COALESCE(disk_crit, 95.0) FROM alert_rules WHERE id = 1"
    )
    rr = cur.fetchone() or (75.0, 80.0, 85.0, 90.0, 92.0, 95.0)
    rules = {
        "cpu_warn": float(rr[0]),
        "mem_warn": float(rr[1]),
        "disk_warn": float(rr[2]),
        "cpu_crit": float(rr[3]),
        "mem_crit": float(rr[4]),
        "disk_crit": float(rr[5]),
    }

    cpus = [float(r[2]) for r in rows]
    loads = [float(r[3]) for r in rows]
    mems = [float(r[4]) for r in rows]
    disks = [float(r[5]) for r in rows]

    cpu_stats = _metric_stats(cpus)
    mem_stats = _metric_stats(mems)
    disk_stats = _metric_stats(disks)
    load_stats = _metric_stats(loads)

    # Time-bucketed trend timeline (up to 36 buckets)
    timeline: List[Dict[str, Any]] = []
    if rows:
        bucket_count = min(36, len(rows))
        step = len(rows) / float(bucket_count)
        for bi in range(bucket_count):
            start = int(bi * step)
            end = max(start + 1, int((bi + 1) * step))
            chunk = rows[start:end]
            if not chunk:
                continue
            c_vals = [float(x[2]) for x in chunk]
            m_vals = [float(x[4]) for x in chunk]
            d_vals = [float(x[5]) for x in chunk]
            timeline.append({
                "ts": chunk[-1][6],
                "avg_cpu": round(sum(c_vals) / len(c_vals), 1),
                "max_cpu": round(max(c_vals), 1),
                "avg_mem": round(sum(m_vals) / len(m_vals), 1),
                "max_mem": round(max(m_vals), 1),
                "avg_disk": round(sum(d_vals) / len(d_vals), 1),
                "samples": len(chunk),
                "has_anomaly": False,
            })

    # Statistical anomaly detection (z > 2.0 + >=5% delta OR threshold breach)
    anomalies: List[Dict[str, Any]] = []
    cpu_mean, cpu_sd = cpu_stats["avg"], cpu_stats["stddev"]
    mem_mean, mem_sd = mem_stats["avg"], mem_stats["stddev"]
    for idx, r in enumerate(rows):
        sid, hname, cval, _, mval, _, ts = r
        cval = float(cval)
        mval = float(mval)
        c_z = ((cval - cpu_mean) / cpu_sd) if cpu_sd > 0.25 else 0.0
        m_z = ((mval - mem_mean) / mem_sd) if mem_sd > 0.25 else 0.0
        flagged = False
        if (c_z >= 2.0 and (cval - cpu_mean) >= 5.0) or cval >= rules["cpu_warn"]:
            flagged = True
            anomalies.append({
                "id": sid,
                "recorded_at": ts,
                "hostname": hname,
                "metric": "CPU",
                "value": round(cval, 1),
                "baseline": round(cpu_mean, 1),
                "z_score": round(c_z, 2),
                "reason": "Threshold breach" if cval >= rules["cpu_warn"] else f"+{round(c_z, 1)}σ spike",
            })
        elif (m_z >= 2.0 and (mval - mem_mean) >= 5.0) or mval >= rules["mem_warn"]:
            flagged = True
            anomalies.append({
                "id": sid,
                "recorded_at": ts,
                "hostname": hname,
                "metric": "Memory",
                "value": round(mval, 1),
                "baseline": round(mem_mean, 1),
                "z_score": round(m_z, 2),
                "reason": "Threshold breach" if mval >= rules["mem_warn"] else f"+{round(m_z, 1)}σ spike",
            })
        if flagged and timeline:
            b_idx = min(len(timeline) - 1, int((idx / max(1, len(rows))) * len(timeline)))
            timeline[b_idx]["has_anomaly"] = True

    # Utilization distribution histogram
    bands = [
        ("0-10%", 0.0, 10.0),
        ("10-25%", 10.0, 25.0),
        ("25-50%", 25.0, 50.0),
        ("50-75%", 50.0, 75.0),
        ("75-90%", 75.0, 90.0),
        ("90-100%", 90.0, 101.0),
    ]
    dist_labels = [b[0] for b in bands]
    cpu_hist = [0] * len(bands)
    mem_hist = [0] * len(bands)
    for c in cpus:
        for i, (_, lo, hi) in enumerate(bands):
            if lo <= c < hi:
                cpu_hist[i] += 1
                break
    for m in mems:
        for i, (_, lo, hi) in enumerate(bands):
            if lo <= m < hi:
                mem_hist[i] += 1
                break

    # Cross-host comparison (always across all hosts in window)
    cur.execute(
        """
        SELECT hostname, cpu_percent, load_1m, mem_percent, disk_percent
        FROM metric_snapshots
        WHERE recorded_at >= datetime('now', ?)
        ORDER BY id ASC
        """,
        (f"-{win_min} minutes",),
    )
    by_host: Dict[str, Dict[str, List[float]]] = {}
    for hr in cur.fetchall():
        entry = by_host.setdefault(hr[0], {"cpu": [], "load": [], "mem": [], "disk": []})
        entry["cpu"].append(float(hr[1]))
        entry["load"].append(float(hr[2]))
        entry["mem"].append(float(hr[3]))
        entry["disk"].append(float(hr[4]))

    host_comparison: List[Dict[str, Any]] = []
    for hname in sorted(by_host.keys()):
        d = by_host[hname]
        cs = _metric_stats(d["cpu"])
        ms = _metric_stats(d["mem"])
        ds = _metric_stats(d["disk"])
        ls = _metric_stats(d["load"])
        host_comparison.append({
            "hostname": hname,
            "samples": len(d["cpu"]),
            "avg_cpu": cs["avg"],
            "p95_cpu": cs["p95"],
            "max_cpu": cs["max"],
            "avg_mem": ms["avg"],
            "p95_mem": ms["p95"],
            "max_mem": ms["max"],
            "avg_disk": ds["avg"],
            "avg_load": ls["avg"],
        })

    # Capacity forecasts (Memory & Disk linear regression on a single consistent host)
    forecast_host = host_filter if (host_filter and host_filter != "all") else (
        max(by_host.keys(), key=lambda h: len(by_host[h]["cpu"])) if by_host else "all"
    )
    fc_rows = [r for r in rows if forecast_host == "all" or r[1] == forecast_host]
    mem_ts_pairs: List[Tuple[float, float]] = []
    disk_ts_pairs: List[Tuple[float, float]] = []
    for r in fc_rows:
        t_sec = _parse_ts(r[6])
        if t_sec is not None:
            mem_ts_pairs.append((t_sec, float(r[4])))
            disk_ts_pairs.append((t_sec, float(r[5])))
    forecast = {
        "host": forecast_host,
        "mem": _linear_forecast(mem_ts_pairs, rules["mem_warn"]),
        "disk": _linear_forecast(disk_ts_pairs, rules["disk_warn"]),
    }

    # Incident & Alert Analytics
    cur.execute(
        """
        SELECT severity, metric_name, acknowledged, auto_resolved, created_at, resolved_at
        FROM alert_events
        WHERE created_at >= datetime('now', ?)
        """,
        (f"-{win_min} minutes",),
    )
    alert_rows = cur.fetchall()
    sev_counts = {"CRITICAL": 0, "WARN": 0}
    metric_counts: Dict[str, int] = {}
    open_cnt = 0
    auto_rec_cnt = 0
    manual_res_cnt = 0
    recovery_secs: List[float] = []

    for sev, mname, ack, auto_res, c_at, r_at in alert_rows:
        s_key = "CRITICAL" if (sev or "").upper() == "CRITICAL" else "WARN"
        sev_counts[s_key] += 1
        metric_counts[mname] = metric_counts.get(mname, 0) + 1
        if not ack:
            open_cnt += 1
        elif auto_res:
            auto_rec_cnt += 1
        else:
            manual_res_cnt += 1
        if c_at and r_at:
            t1 = _parse_ts(c_at)
            t2 = _parse_ts(r_at)
            if t1 is not None and t2 is not None and t2 >= t1:
                recovery_secs.append(t2 - t1)

    mttr_sec = round(sum(recovery_secs) / len(recovery_secs), 1) if recovery_secs else None
    by_metric = [
        {"metric": k, "count": v}
        for k, v in sorted(metric_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    ]

    # Service uptime avg
    cur.execute("SELECT checks_total, checks_ok FROM service_monitors")
    svc_rows = cur.fetchall()
    uptimes = [
        (int(ok) / int(tot)) * 100.0
        for tot, ok in svc_rows
        if tot and int(tot) > 0
    ]
    service_uptime_avg = round(sum(uptimes) / len(uptimes), 1) if uptimes else 100.0

    # Transparent Health / Stability Score (0-100)
    score = 100.0
    score -= min(30.0, open_cnt * 12.0)
    score -= min(25.0, (100.0 - service_uptime_avg) * 0.8)
    if cpu_stats["p95"] > rules["cpu_warn"]:
        score -= min(20.0, (cpu_stats["p95"] - rules["cpu_warn"]) * 0.8)
    if mem_stats["p95"] > rules["mem_warn"]:
        score -= min(20.0, (mem_stats["p95"] - rules["mem_warn"]) * 0.8)
    if disk_stats["current"] > rules["disk_warn"]:
        score -= min(15.0, (disk_stats["current"] - rules["disk_warn"]) * 1.0)
    health_score = max(0, min(100, int(round(score))))
    health_label = (
        "Optimal" if health_score >= 90 else
        "Healthy" if health_score >= 75 else
        "Degraded" if health_score >= 50 else
        "Critical"
    )

    return {
        "ok": True,
        "window_minutes": win_min,
        "host_filter": host_filter or "all",
        "hosts": hosts,
        "sample_count": len(rows),
        "rules": rules,
        "health_score": health_score,
        "health_label": health_label,
        "service_uptime_avg": service_uptime_avg,
        "percentiles": {
            "cpu": cpu_stats,
            "mem": mem_stats,
            "disk": disk_stats,
            "load_1m": load_stats,
        },
        "timeline": timeline,
        "anomalies": list(reversed(anomalies[-15:])),
        "anomaly_count": len(anomalies),
        "distribution": {
            "labels": dist_labels,
            "cpu_counts": cpu_hist,
            "mem_counts": mem_hist,
        },
        "host_comparison": host_comparison,
        "forecast": forecast,
        "incidents": {
            "total": len(alert_rows),
            "open": open_cnt,
            "auto_recovered": auto_rec_cnt,
            "manual_resolved": manual_res_cnt,
            "mttr_seconds": mttr_sec,
            "by_severity": sev_counts,
            "by_metric": by_metric,
        },
    }


def init_db() -> None:
    conn = open_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS metric_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hostname TEXT NOT NULL,
            cpu_percent REAL NOT NULL,
            load_1m REAL NOT NULL,
            mem_used_mb INTEGER NOT NULL,
            mem_total_mb INTEGER NOT NULL,
            mem_percent REAL NOT NULL,
            disk_used_gb REAL NOT NULL,
            disk_total_gb REAL NOT NULL,
            disk_percent REAL NOT NULL,
            process_count INTEGER NOT NULL,
            recorded_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS monitored_servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            hostname TEXT NOT NULL,
            ip_address TEXT NOT NULL,
            environment TEXT NOT NULL,
            os_type TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS service_monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_name TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            protocol TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_rules (
            id INTEGER PRIMARY KEY,
            cpu_warn REAL NOT NULL,
            mem_warn REAL NOT NULL,
            disk_warn REAL NOT NULL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_name TEXT NOT NULL,
            severity TEXT NOT NULL,
            metric_name TEXT NOT NULL,
            metric_value TEXT NOT NULL,
            message TEXT NOT NULL,
            acknowledged INTEGER DEFAULT 0,
            resolved_at DATETIME DEFAULT NULL,
            auto_resolved INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    # Non-destructive migrations
    cur.execute("PRAGMA table_info(monitored_servers)")
    srv_cols = {r[1] for r in cur.fetchall()}
    for col, ddl in [
        ("last_status", "TEXT DEFAULT NULL"),
        ("last_latency_ms", "REAL DEFAULT NULL"),
        ("last_seen", "DATETIME DEFAULT NULL"),
        ("muted", "INTEGER DEFAULT 0"),
    ]:
        if col not in srv_cols:
            cur.execute(f"ALTER TABLE monitored_servers ADD COLUMN {col} {ddl}")

    cur.execute("PRAGMA table_info(service_monitors)")
    svc_cols = {r[1] for r in cur.fetchall()}
    for col, ddl in [
        ("last_status", "TEXT DEFAULT NULL"),
        ("last_latency_ms", "REAL DEFAULT NULL"),
        ("last_checked", "DATETIME DEFAULT NULL"),
        ("muted", "INTEGER DEFAULT 0"),
        ("checks_total", "INTEGER DEFAULT 0"),
        ("checks_ok", "INTEGER DEFAULT 0"),
        ("latency_history", "TEXT DEFAULT '[]'"),
    ]:
        if col not in svc_cols:
            cur.execute(f"ALTER TABLE service_monitors ADD COLUMN {col} {ddl}")

    cur.execute("PRAGMA table_info(alert_rules)")
    rule_cols = {r[1] for r in cur.fetchall()}
    for col, ddl in [
        ("cpu_crit", "REAL DEFAULT 90.0"),
        ("mem_crit", "REAL DEFAULT 92.0"),
        ("disk_crit", "REAL DEFAULT 95.0"),
        ("cooldown_seconds", "INTEGER DEFAULT 300"),
        ("retention_days", "INTEGER DEFAULT 7"),
        ("webhook_url", "TEXT DEFAULT ''"),
    ]:
        if col not in rule_cols:
            cur.execute(f"ALTER TABLE alert_rules ADD COLUMN {col} {ddl}")

    cur.execute("PRAGMA table_info(alert_events)")
    alert_cols = {r[1] for r in cur.fetchall()}
    if "resolved_at" not in alert_cols:
        cur.execute("ALTER TABLE alert_events ADD COLUMN resolved_at DATETIME DEFAULT NULL")
    if "auto_resolved" not in alert_cols:
        cur.execute("ALTER TABLE alert_events ADD COLUMN auto_resolved INTEGER DEFAULT 0")

    cur.execute("SELECT COUNT(*) FROM monitored_servers")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO monitored_servers (name, hostname, ip_address, environment, os_type, role)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("Primary App Node", "ubuntu-wsl-node", "127.0.0.1", "Production", "Ubuntu WSL2", "Application Server"),
                ("Primary Database VM", socket.gethostname(), "192.168.56.1", "Production", "Linux Server VM", "SQLite Database Server"),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM service_monitors")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO service_monitors (service_name, host, port, protocol)
            VALUES (?, ?, ?, ?)
            """,
            [
                ("Dashboard HTTP Server", "127.0.0.1", 8080, "HTTP"),
                ("VM Database Server", "192.168.56.1", 3306, "SQLite/TCP"),
                ("VM SSH Gateway", "192.168.56.1", 2222, "SSH/TCP"),
            ],
        )

    cur.execute("SELECT COUNT(*) FROM alert_rules")
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            INSERT INTO alert_rules (id, cpu_warn, mem_warn, disk_warn, cpu_crit, mem_crit, disk_crit, cooldown_seconds, retention_days, webhook_url)
            VALUES (1, 75.0, 80.0, 85.0, 90.0, 92.0, 95.0, 300, 7, '')
            """
        )

    cur.execute("CREATE INDEX IF NOT EXISTS idx_metric_snapshots_recorded_at ON metric_snapshots(recorded_at)")
    prune_old_snapshots(cur, get_retention_days())

    conn.commit()
    conn.close()


class VMDbHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.wfile.write(b"8.0.40-Ubuntu-VM-SQL\n")
            self.wfile.flush()
            self.request.settimeout(3.5)
            line = self.rfile.readline()
            if not line:
                return
            req = json.loads(line.decode("utf-8"))
            authed, err_msg = verify_credentials(req)
            if not authed:
                self.wfile.write(json.dumps({"ok": False, "error": err_msg}).encode("utf-8") + b"\n")
                return

            action = req.get("action")
            p = req.get("payload") or {}

            # Pure host actions that don't need DB lock
            if action == "host_metrics":
                resp = {"ok": True, "metrics": collect_vm_snapshot()}
                self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
                return

            if action == "logs":
                lines_n = int(p.get("lines", 80))
                resp = {"ok": True, "lines": get_vm_logs(lines_n)}
                self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
                return

            if action == "process_signal":
                resp = signal_vm_process(int(p.get("pid", 0)))
                self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
                return

            conn = open_db()
            cur = conn.cursor()

            if action == "status":
                cur.execute("SELECT COUNT(*) FROM metric_snapshots")
                cnt = cur.fetchone()[0]
                size_kb = round(os.path.getsize(DB_FILE) / 1024.0, 1) if os.path.exists(DB_FILE) else 0.0
                resp = {
                    "ok": True,
                    "count": cnt,
                    "db_size_kb": size_kb,
                    "vm_hostname": socket.gethostname(),
                }

            elif action == "insert":
                cur.execute(
                    """
                    INSERT INTO metric_snapshots (
                        hostname, cpu_percent, load_1m,
                        mem_used_mb, mem_total_mb, mem_percent,
                        disk_used_gb, disk_total_gb, disk_percent,
                        process_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["hostname"],
                        p["cpu_percent"],
                        p["load_1m"],
                        p["mem_used_mb"],
                        p["mem_total_mb"],
                        p["mem_percent"],
                        p["disk_used_gb"],
                        p["disk_total_gb"],
                        p["disk_percent"],
                        p["process_count"],
                    ),
                )
                snap_id = cur.lastrowid

                alert_events = evaluate_alert_rules(cur, p, req.get("cooldown_seconds"))

                for srv_chk in req.get("server_checks") or []:
                    if srv_chk.get("status") == "ONLINE":
                        cur.execute(
                            "UPDATE monitored_servers SET last_status = ?, last_latency_ms = ?, last_seen = COALESCE(?, CURRENT_TIMESTAMP) WHERE id = ?",
                            (srv_chk.get("status"), srv_chk.get("latency_ms"), srv_chk.get("last_seen"), int(srv_chk["id"])),
                        )
                    else:
                        cur.execute(
                            "UPDATE monitored_servers SET last_status = ?, last_latency_ms = ? WHERE id = ?",
                            (srv_chk.get("status"), srv_chk.get("latency_ms"), int(srv_chk["id"])),
                        )

                for svc_chk in req.get("service_checks") or []:
                    sid = int(svc_chk["id"])
                    is_ok = 1 if svc_chk.get("status") == "ONLINE" else 0
                    cur.execute("SELECT latency_history FROM service_monitors WHERE id = ?", (sid,))
                    row_hist = cur.fetchone()
                    hist: List[Any] = []
                    if row_hist and row_hist[0]:
                        try:
                            hist = json.loads(row_hist[0])
                        except Exception:
                            hist = []
                    hist.append(svc_chk.get("latency_ms"))
                    hist = hist[-20:]
                    cur.execute(
                        """
                        UPDATE service_monitors
                        SET last_status = ?,
                            last_latency_ms = ?,
                            last_checked = COALESCE(?, CURRENT_TIMESTAMP),
                            checks_total = COALESCE(checks_total, 0) + 1,
                            checks_ok = COALESCE(checks_ok, 0) + ?,
                            latency_history = ?
                        WHERE id = ?
                        """,
                        (
                            svc_chk.get("status"),
                            svc_chk.get("latency_ms"),
                            svc_chk.get("last_checked"),
                            is_ok,
                            json.dumps(hist),
                            sid,
                        ),
                    )

                for rec in req.get("service_recoveries") or []:
                    cur.execute(
                        """
                        UPDATE alert_events
                        SET acknowledged = 1,
                            auto_resolved = 1,
                            resolved_at = CURRENT_TIMESTAMP,
                            message = message || ' — Recovered (' || ? || ')'
                        WHERE metric_name = ? AND acknowledged = 0 AND resolved_at IS NULL
                        """,
                        (rec.get("detail", "port reachable"), rec["metric_name"]),
                    )

                cur.execute("SELECT retention_days FROM alert_rules WHERE id = 1")
                r_ret = cur.fetchone()
                ret_days = int(r_ret[0]) if (r_ret and r_ret[0]) else get_retention_days(req.get("retention_days"))
                prune_old_snapshots(cur, ret_days)
                conn.commit()
                resp = {"ok": True, "id": snap_id, "alert_events": alert_events}

            elif action == "save_checks":
                for srv_chk in req.get("server_checks") or []:
                    if srv_chk.get("status") == "ONLINE":
                        cur.execute(
                            "UPDATE monitored_servers SET last_status = ?, last_latency_ms = ?, last_seen = COALESCE(?, CURRENT_TIMESTAMP) WHERE id = ?",
                            (srv_chk.get("status"), srv_chk.get("latency_ms"), srv_chk.get("last_seen"), int(srv_chk["id"])),
                        )
                    else:
                        cur.execute(
                            "UPDATE monitored_servers SET last_status = ?, last_latency_ms = ? WHERE id = ?",
                            (srv_chk.get("status"), srv_chk.get("latency_ms"), int(srv_chk["id"])),
                        )
                for svc_chk in req.get("service_checks") or []:
                    sid = int(svc_chk["id"])
                    is_ok = 1 if svc_chk.get("status") == "ONLINE" else 0
                    cur.execute("SELECT latency_history FROM service_monitors WHERE id = ?", (sid,))
                    row_hist = cur.fetchone()
                    hist = []
                    if row_hist and row_hist[0]:
                        try:
                            hist = json.loads(row_hist[0])
                        except Exception:
                            hist = []
                    hist.append(svc_chk.get("latency_ms"))
                    hist = hist[-20:]
                    cur.execute(
                        """
                        UPDATE service_monitors
                        SET last_status = ?,
                            last_latency_ms = ?,
                            last_checked = COALESCE(?, CURRENT_TIMESTAMP),
                            checks_total = COALESCE(checks_total, 0) + 1,
                            checks_ok = COALESCE(checks_ok, 0) + ?,
                            latency_history = ?
                        WHERE id = ?
                        """,
                        (
                            svc_chk.get("status"),
                            svc_chk.get("latency_ms"),
                            svc_chk.get("last_checked"),
                            is_ok,
                            json.dumps(hist),
                            sid,
                        ),
                    )
                for rec in req.get("service_recoveries") or []:
                    cur.execute(
                        """
                        UPDATE alert_events
                        SET acknowledged = 1,
                            auto_resolved = 1,
                            resolved_at = CURRENT_TIMESTAMP,
                            message = message || ' — Recovered (' || ? || ')'
                        WHERE metric_name = ? AND acknowledged = 0 AND resolved_at IS NULL
                        """,
                        (rec.get("detail", "port reachable"), rec["metric_name"]),
                    )
                conn.commit()
                resp = {"ok": True}

            elif action == "select":
                limit = max(1, min(5000, int(req.get("limit", 15))))
                minutes_raw = req.get("minutes")
                minutes = None
                if minutes_raw is not None:
                    try:
                        parsed_min = int(minutes_raw)
                        if parsed_min > 0:
                            minutes = parsed_min
                    except (TypeError, ValueError):
                        minutes = None

                if minutes is not None:
                    cur.execute(
                        """
                        SELECT id, hostname, cpu_percent, load_1m,
                               mem_used_mb, mem_total_mb, mem_percent,
                               disk_used_gb, disk_total_gb, disk_percent,
                               process_count, recorded_at
                        FROM metric_snapshots
                        WHERE recorded_at >= datetime('now', ?)
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (f"-{minutes} minutes", limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id, hostname, cpu_percent, load_1m,
                               mem_used_mb, mem_total_mb, mem_percent,
                               disk_used_gb, disk_total_gb, disk_percent,
                               process_count, recorded_at
                        FROM metric_snapshots
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (limit,),
                    )
                resp = {"ok": True, "rows": cur.fetchall()}

            elif action == "get_state":
                cur.execute(
                    "SELECT id, name, hostname, ip_address, environment, os_type, role, created_at, last_status, last_latency_ms, last_seen, COALESCE(muted, 0) FROM monitored_servers ORDER BY id ASC"
                )
                servers = [
                    {
                        "id": r[0],
                        "name": r[1],
                        "hostname": r[2],
                        "ip_address": r[3],
                        "environment": r[4],
                        "os_type": r[5],
                        "role": r[6],
                        "created_at": r[7],
                        "status": r[8] or "UNCHECKED",
                        "latency_ms": r[9],
                        "last_seen": r[10],
                        "muted": bool(r[11]),
                    }
                    for r in cur.fetchall()
                ]
                cur.execute(
                    "SELECT id, service_name, host, port, protocol, last_status, last_latency_ms, last_checked, COALESCE(muted, 0), COALESCE(checks_total, 0), COALESCE(checks_ok, 0), COALESCE(latency_history, '[]') FROM service_monitors ORDER BY id ASC"
                )
                services = []
                for r in cur.fetchall():
                    try:
                        lhist = json.loads(r[11] or "[]")
                    except Exception:
                        lhist = []
                    total_c = int(r[9] or 0)
                    ok_c = int(r[10] or 0)
                    services.append({
                        "id": r[0],
                        "service_name": r[1],
                        "host": r[2],
                        "port": r[3],
                        "protocol": r[4],
                        "status": r[5] or "UNCHECKED",
                        "latency_ms": r[6],
                        "last_checked": r[7],
                        "muted": bool(r[8]),
                        "checks_total": total_c,
                        "checks_ok": ok_c,
                        "uptime_percent": round((ok_c / total_c) * 100.0, 1) if total_c > 0 else None,
                        "latency_history": lhist,
                    })

                cur.execute(
                    "SELECT cpu_warn, mem_warn, disk_warn, COALESCE(cpu_crit, 90.0), COALESCE(mem_crit, 92.0), COALESCE(disk_crit, 95.0), COALESCE(cooldown_seconds, 300), COALESCE(retention_days, 7), COALESCE(webhook_url, '') FROM alert_rules WHERE id = 1"
                )
                r_row = cur.fetchone() or (75.0, 80.0, 85.0, 90.0, 92.0, 95.0, 300, 7, "")
                rules = {
                    "cpu_warn": r_row[0],
                    "mem_warn": r_row[1],
                    "disk_warn": r_row[2],
                    "cpu_crit": r_row[3],
                    "mem_crit": r_row[4],
                    "disk_crit": r_row[5],
                    "cooldown_seconds": int(r_row[6]),
                    "retention_days": int(r_row[7]),
                    "webhook_url": r_row[8] or "",
                }

                cur.execute(
                    "SELECT id, server_name, severity, metric_name, metric_value, message, acknowledged, created_at, resolved_at, auto_resolved FROM alert_events ORDER BY id DESC LIMIT 30"
                )
                alerts = [
                    {
                        "id": r[0],
                        "server_name": r[1],
                        "severity": r[2],
                        "metric_name": r[3],
                        "metric_value": r[4],
                        "message": r[5],
                        "acknowledged": bool(r[6]),
                        "created_at": r[7],
                        "resolved_at": r[8],
                        "auto_resolved": bool(r[9]),
                    }
                    for r in cur.fetchall()
                ]
                resp = {"ok": True, "servers": servers, "services": services, "rules": rules, "alerts": alerts}

            elif action == "add_server":
                cur.execute(
                    "INSERT INTO monitored_servers (name, hostname, ip_address, environment, os_type, role) VALUES (?, ?, ?, ?, ?, ?)",
                    (p["name"], p["hostname"], p["ip_address"], p["environment"], p["os_type"], p.get("role", "Application Node")),
                )
                conn.commit()
                resp = {"ok": True, "id": cur.lastrowid}

            elif action == "update_server":
                fields = []
                vals: List[Any] = []
                for col in ("name", "hostname", "ip_address", "environment", "os_type", "role"):
                    if col in p and p[col] is not None:
                        fields.append(f"{col} = ?")
                        vals.append(str(p[col]).strip())
                if "muted" in p and p["muted"] is not None:
                    fields.append("muted = ?")
                    vals.append(1 if p["muted"] else 0)
                if fields:
                    vals.append(int(p["id"]))
                    cur.execute(f"UPDATE monitored_servers SET {', '.join(fields)} WHERE id = ?", vals)
                    conn.commit()
                resp = {"ok": True}

            elif action == "delete_server":
                cur.execute("DELETE FROM monitored_servers WHERE id = ?", (int(p["id"]),))
                conn.commit()
                resp = {"ok": True}

            elif action == "add_service":
                cur.execute(
                    "INSERT INTO service_monitors (service_name, host, port, protocol) VALUES (?, ?, ?, ?)",
                    (p["service_name"], p["host"], int(p["port"]), p.get("protocol", "TCP")),
                )
                conn.commit()
                resp = {"ok": True, "id": cur.lastrowid}

            elif action == "update_service":
                fields = []
                vals = []
                for col in ("service_name", "host", "protocol"):
                    if col in p and p[col] is not None:
                        fields.append(f"{col} = ?")
                        vals.append(str(p[col]).strip())
                if "port" in p and p["port"] is not None:
                    fields.append("port = ?")
                    vals.append(int(p["port"]))
                if "muted" in p and p["muted"] is not None:
                    fields.append("muted = ?")
                    vals.append(1 if p["muted"] else 0)
                if fields:
                    vals.append(int(p["id"]))
                    cur.execute(f"UPDATE service_monitors SET {', '.join(fields)} WHERE id = ?", vals)
                    conn.commit()
                resp = {"ok": True}

            elif action == "delete_service":
                cur.execute("DELETE FROM service_monitors WHERE id = ?", (int(p["id"]),))
                conn.commit()
                resp = {"ok": True}

            elif action == "update_rules":
                cur.execute(
                    """
                    UPDATE alert_rules
                    SET cpu_warn = ?, mem_warn = ?, disk_warn = ?,
                        cpu_crit = ?, mem_crit = ?, disk_crit = ?,
                        cooldown_seconds = ?, retention_days = ?, webhook_url = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """,
                    (
                        float(p["cpu_warn"]),
                        float(p["mem_warn"]),
                        float(p["disk_warn"]),
                        float(p.get("cpu_crit", 90.0)),
                        float(p.get("mem_crit", 92.0)),
                        float(p.get("disk_crit", 95.0)),
                        max(0, int(p.get("cooldown_seconds", 300))),
                        max(1, int(p.get("retention_days", 7))),
                        str(p.get("webhook_url", "")).strip(),
                    ),
                )
                conn.commit()
                resp = {"ok": True}

            elif action == "create_alert":
                cur.execute(
                    "INSERT INTO alert_events (server_name, severity, metric_name, metric_value, message) VALUES (?, ?, ?, ?, ?)",
                    (p["server_name"], p["severity"], p["metric_name"], p["metric_value"], p["message"]),
                )
                conn.commit()
                resp = {"ok": True, "id": cur.lastrowid}

            elif action == "ack_alert":
                cur.execute(
                    "UPDATE alert_events SET acknowledged = 1, resolved_at = COALESCE(resolved_at, CURRENT_TIMESTAMP) WHERE id = ?",
                    (int(p["id"]),),
                )
                conn.commit()
                resp = {"ok": True}

            elif action == "ack_all_alerts":
                cur.execute(
                    "UPDATE alert_events SET acknowledged = 1, resolved_at = COALESCE(resolved_at, CURRENT_TIMESTAMP) WHERE acknowledged = 0"
                )
                conn.commit()
                resp = {"ok": True, "updated": cur.rowcount}

            elif action == "prune_now":
                days = get_retention_days(p.get("retention_days"))
                deleted = prune_old_snapshots(cur, days)
                conn.commit()
                cur.execute("SELECT COUNT(*) FROM metric_snapshots")
                remaining = cur.fetchone()[0]
                size_kb = round(os.path.getsize(DB_FILE) / 1024.0, 1) if os.path.exists(DB_FILE) else 0.0
                resp = {"ok": True, "deleted": deleted, "remaining": remaining, "db_size_kb": size_kb}

            elif action == "analytics":
                minutes = int(p.get("minutes", 1440))
                host_filter = str(p.get("host", "all") or "all").strip()
                resp = compute_analytics(cur, minutes=minutes, host_filter=host_filter)

            else:
                resp = {"ok": False, "error": f"Unknown action: {action}"}

            conn.close()
            self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
        except Exception as exc:
            try:
                self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
            except Exception:
                pass


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    if not os.environ.get("DB_USER") or not os.environ.get("DB_PASSWORD"):
        print("WARNING: DB_USER and DB_PASSWORD are not set. All RPC clients will be rejected until configured in .env or environment variables.")
    init_db()
    port = int(os.environ.get("DB_PORT", "3306"))
    srv = ThreadedTCPServer(("0.0.0.0", port), VMDbHandler)
    print(f"VM SQLite RPC Daemon listening on 0.0.0.0:{port} (db={DB_FILE})", flush=True)
    srv.serve_forever()
