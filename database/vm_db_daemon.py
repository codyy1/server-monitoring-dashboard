#!/usr/bin/env python3
"""SQLite-backed TCP JSON-RPC Database Daemon running inside the Ubuntu Server VirtualBox VM on port 3306."""

import hmac
import json
import os
import socket
import socketserver
import sqlite3
from typing import Tuple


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


def evaluate_alert_rules(cur: sqlite3.Cursor, p: dict, cooldown_seconds: int) -> None:
    cur.execute("SELECT cpu_warn, mem_warn, disk_warn FROM alert_rules WHERE id = 1")
    rule = cur.fetchone()
    if not rule:
        return

    server_name = p["hostname"]
    checks = [
        ("CPU Load", float(p["cpu_percent"]), float(rule[0]), "CPU usage"),
        ("Memory Usage", float(p["mem_percent"]), float(rule[1]), "Memory usage"),
        ("Disk Usage", float(p["disk_percent"]), float(rule[2]), "Disk usage"),
    ]

    for metric_name, val, warn_thr, label in checks:
        crit_thr = min(95.0, warn_thr + 10.0)
        if val >= warn_thr:
            severity = "CRITICAL" if val >= crit_thr else "WARN"
            new_rank = _severity_rank(severity)

            # Check currently open alerts for this server + metric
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

            # Check cooldown window for recent same-or-higher severity alerts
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

            cur.execute(
                "INSERT INTO alert_events (server_name, severity, metric_name, metric_value, message) VALUES (?, ?, ?, ?, ?)",
                (
                    server_name,
                    severity,
                    metric_name,
                    f"{val:.1f}%",
                    f"{label} {val:.1f}% exceeded threshold {warn_thr:.1f}%",
                ),
            )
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


def prune_old_snapshots(cur: sqlite3.Cursor, days: int) -> None:
    cur.execute(
        "DELETE FROM metric_snapshots WHERE recorded_at < datetime('now', ?)",
        (f"-{max(1, int(days))} days",),
    )


def init_db() -> None:
    conn = sqlite3.connect(DB_FILE)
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

    cur.execute("PRAGMA table_info(monitored_servers)")
    existing_srv_cols = {r[1] for r in cur.fetchall()}
    if "last_status" not in existing_srv_cols:
        cur.execute("ALTER TABLE monitored_servers ADD COLUMN last_status TEXT DEFAULT NULL")
    if "last_latency_ms" not in existing_srv_cols:
        cur.execute("ALTER TABLE monitored_servers ADD COLUMN last_latency_ms REAL DEFAULT NULL")
    if "last_seen" not in existing_srv_cols:
        cur.execute("ALTER TABLE monitored_servers ADD COLUMN last_seen DATETIME DEFAULT NULL")

    cur.execute("PRAGMA table_info(service_monitors)")
    existing_svc_cols = {r[1] for r in cur.fetchall()}
    if "last_status" not in existing_svc_cols:
        cur.execute("ALTER TABLE service_monitors ADD COLUMN last_status TEXT DEFAULT NULL")
    if "last_latency_ms" not in existing_svc_cols:
        cur.execute("ALTER TABLE service_monitors ADD COLUMN last_latency_ms REAL DEFAULT NULL")
    if "last_checked" not in existing_svc_cols:
        cur.execute("ALTER TABLE service_monitors ADD COLUMN last_checked DATETIME DEFAULT NULL")

    cur.execute("PRAGMA table_info(alert_events)")
    existing_alert_cols = {r[1] for r in cur.fetchall()}
    if "resolved_at" not in existing_alert_cols:
        cur.execute("ALTER TABLE alert_events ADD COLUMN resolved_at DATETIME DEFAULT NULL")
    if "auto_resolved" not in existing_alert_cols:
        cur.execute("ALTER TABLE alert_events ADD COLUMN auto_resolved INTEGER DEFAULT 0")

    cur.execute("SELECT COUNT(*) FROM monitored_servers")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            """
            INSERT INTO monitored_servers (name, hostname, ip_address, environment, os_type, role)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("Primary App Node", "ubuntu-wsl-node", "127.0.0.1", "Production", "Ubuntu 22.04 LTS", "Application Server"),
                ("Primary Database VM", socket.gethostname(), "192.168.56.1", "Production", "Ubuntu Server VM", "SQLite Database Server"),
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
            "INSERT INTO alert_rules (id, cpu_warn, mem_warn, disk_warn) VALUES (1, 75.0, 80.0, 85.0)"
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
            self.request.settimeout(2.5)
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
            conn = sqlite3.connect(DB_FILE)
            cur = conn.cursor()

            if action == "status":
                cur.execute("SELECT COUNT(*) FROM metric_snapshots")
                cnt = cur.fetchone()[0]
                resp = {"ok": True, "count": cnt, "vm_hostname": socket.gethostname()}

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

                evaluate_alert_rules(cur, p, get_cooldown_seconds(req.get("cooldown_seconds")))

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
                    cur.execute(
                        "UPDATE service_monitors SET last_status = ?, last_latency_ms = ?, last_checked = COALESCE(?, CURRENT_TIMESTAMP) WHERE id = ?",
                        (svc_chk.get("status"), svc_chk.get("latency_ms"), svc_chk.get("last_checked"), int(svc_chk["id"])),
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

                prune_old_snapshots(cur, get_retention_days(req.get("retention_days")))
                conn.commit()
                resp = {"ok": True, "id": snap_id}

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
                cur.execute("SELECT id, name, hostname, ip_address, environment, os_type, role, created_at, last_status, last_latency_ms, last_seen FROM monitored_servers ORDER BY id ASC")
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
                    }
                    for r in cur.fetchall()
                ]
                cur.execute("SELECT id, service_name, host, port, protocol, last_status, last_latency_ms, last_checked FROM service_monitors ORDER BY id ASC")
                services = [
                    {
                        "id": r[0],
                        "service_name": r[1],
                        "host": r[2],
                        "port": r[3],
                        "protocol": r[4],
                        "status": r[5] or "UNCHECKED",
                        "latency_ms": r[6],
                        "last_checked": r[7],
                    }
                    for r in cur.fetchall()
                ]
                cur.execute("SELECT cpu_warn, mem_warn, disk_warn FROM alert_rules WHERE id = 1")
                r_row = cur.fetchone() or (75.0, 80.0, 85.0)
                rules = {"cpu_warn": r_row[0], "mem_warn": r_row[1], "disk_warn": r_row[2]}

                cur.execute("SELECT id, server_name, severity, metric_name, metric_value, message, acknowledged, created_at, resolved_at, auto_resolved FROM alert_events ORDER BY id DESC LIMIT 25")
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

            elif action == "delete_service":
                cur.execute("DELETE FROM service_monitors WHERE id = ?", (int(p["id"]),))
                conn.commit()
                resp = {"ok": True}

            elif action == "update_rules":
                cur.execute(
                    "UPDATE alert_rules SET cpu_warn = ?, mem_warn = ?, disk_warn = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
                    (float(p["cpu_warn"]), float(p["mem_warn"]), float(p["disk_warn"])),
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
    print(f"VM SQLite RPC Daemon listening on 0.0.0.0:{port} (db={DB_FILE})")
    srv.serve_forever()
