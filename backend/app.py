#!/usr/bin/env python3
"""User-Facing Server Monitoring Dashboard REST API & Web Server."""

import json
import mimetypes
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from auth import SessionAuthManager
from collector import collect_snapshot, get_local_system_logs, signal_local_process
from db import VMDatabaseBridge

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.abspath(os.path.join(PROJECT_ROOT, "frontend"))
DB_BRIDGE = VMDatabaseBridge()
AUTH = SessionAuthManager()
_COLLECT_LOCK = threading.Lock()
RANGE_MINUTES = {"15m": 15, "1h": 60, "24h": 1440, "7d": 10080}


def safe_collect_snapshot() -> dict:
    with _COLLECT_LOCK:
        return collect_snapshot()


def parse_range_minutes(qs: dict) -> Optional[int]:
    raw_range = qs.get("range", [None])[0]
    if raw_range in RANGE_MINUTES:
        return RANGE_MINUTES[raw_range]
    raw_min = qs.get("minutes", [None])[0]
    if raw_min is not None:
        try:
            val = int(raw_min)
            if val > 0:
                return min(val, 1440 * 30)
        except ValueError:
            pass
    return None


def _background_collector(interval_sec: int, stop_event: threading.Event) -> None:
    while not stop_event.wait(interval_sec):
        try:
            snap = safe_collect_snapshot()
            DB_BRIDGE.run_health_checks(snap)
            DB_BRIDGE.record_snapshot(snap)
            vm_snap = DB_BRIDGE.get_vm_metrics()
            if vm_snap:
                DB_BRIDGE.record_snapshot(vm_snap)
        except Exception:
            pass


class MonitorRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        pass

    def _send_json(self, payload: dict, status: int = 200, extra_headers: Optional[list] = None) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _current_session(self) -> Optional[dict]:
        return AUTH.get_session(self.headers.get("Cookie"))

    def _serve_static(self, rel_path: str) -> None:
        if rel_path in ("", "/"):
            rel_path = "index.html"
        clean_path = os.path.normpath(rel_path.lstrip("/"))
        full_path = os.path.abspath(os.path.join(FRONTEND_DIR, clean_path))

        try:
            in_frontend = os.path.commonpath([FRONTEND_DIR, full_path]) == FRONTEND_DIR
        except ValueError:
            in_frontend = False

        if not in_frontend or not os.path.isfile(full_path):
            self._send_json({"error": "Not found"}, status=404)
            return

        ctype, _ = mimetypes.guess_type(full_path)
        if not ctype:
            ctype = "application/octet-stream"

        with open(full_path, "rb") as fh:
            content = fh.read()

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        sess = self._current_session()

        if route == "/api/auth/me":
            self._send_json({
                "auth_enabled": AUTH.enabled,
                "authenticated": bool(sess),
                "user": sess["user"] if sess else None,
            })
            return

        if route in ("/login", "/login.html"):
            if not AUTH.enabled or sess:
                self._send_redirect("/")
                return
            self._serve_static("login.html")
            return

        if route in ("", "/", "/index.html"):
            if AUTH.enabled and not sess:
                self._send_redirect("/login")
                return
            self._serve_static("index.html")
            return

        if route.startswith("/api/") and not sess:
            self._send_json({"error": "Authentication required"}, status=401)
            return

        if route == "/api/dashboard":
            qs = parse_qs(parsed.query)
            minutes = parse_range_minutes(qs)
            requested_node = (qs.get("node", ["wsl"])[0] or "wsl").strip().lower()
            limit = 3000 if minutes else 20

            wsl_snap = safe_collect_snapshot()
            db_status = DB_BRIDGE.get_status()
            vm_snap = DB_BRIDGE.get_vm_metrics() if db_status.get("db_authenticated") else None

            active_node = "vm" if (requested_node == "vm" and vm_snap is not None) else "wsl"
            active_metrics = vm_snap if active_node == "vm" else wsl_snap

            nodes = [
                {
                    "id": "wsl",
                    "label": f"WSL2 ({wsl_snap['host']['hostname']})",
                    "distro": wsl_snap["host"]["distro"],
                    "online": True,
                },
                {
                    "id": "vm",
                    "label": f"VirtualBox VM ({vm_snap['host']['hostname']})" if vm_snap else "VirtualBox VM (Offline)",
                    "distro": vm_snap["host"]["distro"] if vm_snap else "Unavailable",
                    "online": vm_snap is not None,
                },
            ]

            state = DB_BRIDGE.get_dashboard_state(wsl_snap, vm_snapshot=vm_snap)
            history = DB_BRIDGE.get_recent_snapshots(limit=limit, minutes=minutes)
            self._send_json(
                {
                    "active_node": active_node,
                    "nodes": nodes,
                    "metrics": active_metrics,
                    "wsl_metrics": wsl_snap,
                    "vm_online": vm_snap is not None,
                    "database": db_status,
                    "servers": state["servers"],
                    "services": state["services"],
                    "rules": state["rules"],
                    "alerts": state["alerts"],
                    "snapshots": history,
                }
            )
            return

        if route == "/api/metrics":
            snap = safe_collect_snapshot()
            db_status = DB_BRIDGE.get_status()
            self._send_json({"metrics": snap, "database": db_status})
            return

        if route == "/api/history":
            qs = parse_qs(parsed.query)
            minutes = parse_range_minutes(qs)
            default_limit = 3000 if minutes else 20
            try:
                limit = int(qs.get("limit", [str(default_limit)])[0])
            except ValueError:
                limit = default_limit
            rows = DB_BRIDGE.get_recent_snapshots(limit=min(3000, max(1, limit)), minutes=minutes)
            self._send_json({"snapshots": rows, "database": DB_BRIDGE.get_status()})
            return

        if route == "/api/analytics":
            qs = parse_qs(parsed.query)
            minutes = parse_range_minutes(qs) or 1440
            host_filter = (qs.get("host", ["all"])[0] or "all").strip()
            analytics = DB_BRIDGE.get_analytics(minutes=minutes, host_filter=host_filter)
            self._send_json({"analytics": analytics, "database": DB_BRIDGE.get_status()})
            return

        if route == "/api/logs":
            qs = parse_qs(parsed.query)
            source = (qs.get("source", ["wsl"])[0] or "wsl").strip().lower()
            try:
                lines_n = min(200, max(10, int(qs.get("lines", ["80"])[0])))
            except ValueError:
                lines_n = 80
            if source == "vm":
                lines = DB_BRIDGE.get_vm_logs(lines_n)
            else:
                app_logs = DB_BRIDGE.get_app_logs(lines_n)
                sys_logs = get_local_system_logs(max(20, lines_n // 2))
                lines = app_logs + ([""] + sys_logs if sys_logs else [])
            self._send_json({"source": source, "lines": lines[-lines_n:]})
            return

        if route == "/api/db/status":
            self._send_json({"database": DB_BRIDGE.get_status()})
            return

        self._serve_static(route)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            data = {}

        if route == "/api/auth/login":
            client_ip = self.client_address[0] if self.client_address else "127.0.0.1"
            ok, status, msg, token, ttl = AUTH.authenticate(
                username=str(data.get("username", "")),
                password=str(data.get("password", "")),
                client_ip=client_ip,
                remember=bool(data.get("remember", False)),
            )
            if ok:
                DB_BRIDGE.add_log(f"Operator '{AUTH.admin_user}' signed in from {client_ip}")
                hdrs = [("Set-Cookie", AUTH.make_set_cookie(token, ttl))] if token else None
                self._send_json({"ok": True, "user": AUTH.admin_user, "message": msg}, status=200, extra_headers=hdrs)
            else:
                DB_BRIDGE.add_log(f"Failed login attempt from {client_ip} (HTTP {status})")
                self._send_json({"ok": False, "error": msg}, status=status)
            return

        if route == "/api/auth/logout":
            user = AUTH.revoke(self.headers.get("Cookie"))
            if user:
                DB_BRIDGE.add_log(f"Operator '{user}' signed out")
            self._send_json({"ok": True}, status=200, extra_headers=[("Set-Cookie", AUTH.make_clear_cookie())])
            return

        if not self._current_session():
            self._send_json({"error": "Authentication required"}, status=401)
            return

        if route == "/api/snapshots/record":
            snap = safe_collect_snapshot()
            saved = DB_BRIDGE.record_snapshot(snap)
            self._send_json({"recorded": saved, "database": DB_BRIDGE.get_status()}, status=201)
            return

        if route == "/api/probe/now":
            snap = safe_collect_snapshot()
            res = DB_BRIDGE.probe_now(snap)
            self._send_json({"result": res})
            return

        if route == "/api/servers":
            res = DB_BRIDGE.add_server(data)
            self._send_json({"result": res}, status=201)
            return

        if route == "/api/servers/update":
            res = DB_BRIDGE.update_server(data)
            self._send_json({"result": res})
            return

        if route == "/api/servers/delete":
            res = DB_BRIDGE.delete_server(int(data.get("id", 0)))
            self._send_json({"result": res})
            return

        if route == "/api/services":
            res = DB_BRIDGE.add_service(data)
            self._send_json({"result": res}, status=201)
            return

        if route == "/api/services/update":
            res = DB_BRIDGE.update_service(data)
            self._send_json({"result": res})
            return

        if route == "/api/services/delete":
            res = DB_BRIDGE.delete_service(int(data.get("id", 0)))
            self._send_json({"result": res})
            return

        if route == "/api/alerts/rules":
            res = DB_BRIDGE.update_rules(data)
            self._send_json({"result": res})
            return

        if route == "/api/alerts/test":
            res = DB_BRIDGE.create_alert(data)
            self._send_json({"result": res}, status=201)
            return

        if route == "/api/alerts/ack":
            res = DB_BRIDGE.ack_alert(int(data.get("id", 0)))
            self._send_json({"result": res})
            return

        if route == "/api/alerts/ack-all":
            res = DB_BRIDGE.ack_all_alerts()
            self._send_json({"result": res})
            return

        if route == "/api/alerts/webhook-test":
            res = DB_BRIDGE.test_webhook(data.get("webhook_url"))
            self._send_json({"result": res})
            return

        if route == "/api/processes/signal":
            pid = int(data.get("pid", 0))
            node = str(data.get("node", "wsl")).strip().lower()
            if node == "vm":
                res = DB_BRIDGE.signal_vm_process(pid)
            else:
                res = signal_local_process(pid)
                DB_BRIDGE.add_log(f"Process SIGTERM (wsl pid={pid}): {'OK' if res.get('ok') else res.get('error')}")
            self._send_json({"result": res})
            return

        if route == "/api/db/prune":
            res = DB_BRIDGE.prune_now(data.get("retention_days"))
            self._send_json({"result": res})
            return

        if route == "/api/db/config":
            DB_BRIDGE.update_config(
                host=data.get("host"),
                port=data.get("port"),
                user=data.get("user"),
                password=data.get("password"),
                database=data.get("database"),
            )
            self._send_json({"database": DB_BRIDGE.get_status()})
            return

        self._send_json({"error": "Unknown endpoint"}, status=404)


def main() -> None:
    host = os.environ.get("APP_HOST", "0.0.0.0")
    port = int(os.environ.get("APP_PORT", "8080"))
    try:
        collect_interval = max(1, int(os.environ.get("COLLECT_INTERVAL_SECONDS", "30")))
    except ValueError:
        collect_interval = 30

    server = ThreadingHTTPServer((host, port), MonitorRequestHandler)
    DB_BRIDGE.add_log(f"Dashboard server started on http://{host}:{port} (interval={collect_interval}s)")
    initial_snap = safe_collect_snapshot()
    DB_BRIDGE.run_health_checks(initial_snap)
    DB_BRIDGE.record_snapshot(initial_snap)
    initial_vm = DB_BRIDGE.get_vm_metrics()
    if initial_vm:
        DB_BRIDGE.record_snapshot(initial_vm)

    stop_event = threading.Event()
    collector_thread = threading.Thread(
        target=_background_collector,
        args=(collect_interval, stop_event),
        name="snapshot-collector",
        daemon=True,
    )
    collector_thread.start()

    print(f"Server Monitoring Dashboard listening on http://{host}:{port} (auto-collect every {collect_interval}s)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
