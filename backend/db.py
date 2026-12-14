#!/usr/bin/env python3
"""Database connector for the VirtualBox VM database supporting fleet servers, service checks, alerts, webhooks, logs, and snapshots."""

import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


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


def check_tcp_port(host: str, port: int, timeout: float = 0.8) -> Dict[str, Any]:
    t0 = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, int(port)))
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {"status": "ONLINE", "latency_ms": ms}
    except Exception:
        return {"status": "OFFLINE", "latency_ms": None}
    finally:
        sock.close()


class VMDatabaseBridge:
    def __init__(self) -> None:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        load_env_file(os.path.join(project_root, ".env"))

        self.host = os.environ.get("DB_HOST", "192.168.56.1")
        self.port = int(os.environ.get("DB_PORT", "3306"))
        self.user = os.environ.get("DB_USER", "")
        self.password = os.environ.get("DB_PASSWORD", "")
        self.database = os.environ.get("DB_NAME", "os_monitor")
        try:
            self.app_port = int(os.environ.get("APP_PORT", "8080"))
        except ValueError:
            self.app_port = 8080
        try:
            self.retention_days = max(1, int(os.environ.get("RETENTION_DAYS", "7")))
        except ValueError:
            self.retention_days = 7
        try:
            self.alert_cooldown_seconds = max(0, int(os.environ.get("ALERT_COOLDOWN_SECONDS", "300")))
        except ValueError:
            self.alert_cooldown_seconds = 300

        self._lock = threading.Lock()
        self._next_buffer_id = 1
        self._next_alert_id = 1
        self._next_server_id = 3
        self._next_service_id = 4
        self._memory_buffer: List[Dict[str, Any]] = []
        self._app_logs: List[str] = []
        self._server_checks: Dict[int, Dict[str, Any]] = {}
        self._service_checks: Dict[int, Dict[str, Any]] = {}
        self._pending_server_checks: List[Dict[str, Any]] = []
        self._pending_service_checks: List[Dict[str, Any]] = []
        self._pending_service_recoveries: List[Dict[str, Any]] = []
        self._fallback_servers: List[Dict[str, Any]] = [
            {"id": 1, "name": "Primary App Node", "hostname": "ubuntu-wsl-node", "ip_address": "127.0.0.1", "environment": "Production", "os_type": "Ubuntu WSL2", "role": "Application Server", "muted": False},
            {"id": 2, "name": "Primary Database VM", "hostname": "ubuntu-vm-db", "ip_address": "192.168.56.1", "environment": "Production", "os_type": "Linux Server VM", "role": "SQLite Database Server", "muted": False},
        ]
        self._fallback_services: List[Dict[str, Any]] = [
            {"id": 1, "service_name": "Dashboard HTTP Server", "host": "127.0.0.1", "port": 8080, "protocol": "HTTP", "muted": False, "checks_total": 0, "checks_ok": 0, "latency_history": []},
            {"id": 2, "service_name": "VM Database Server", "host": "192.168.56.1", "port": 3306, "protocol": "SQLite/TCP", "muted": False, "checks_total": 0, "checks_ok": 0, "latency_history": []},
            {"id": 3, "service_name": "VM SSH Gateway", "host": "192.168.56.1", "port": 2222, "protocol": "SSH/TCP", "muted": False, "checks_total": 0, "checks_ok": 0, "latency_history": []},
        ]
        self._fallback_rules: Dict[str, Any] = {
            "cpu_warn": 75.0,
            "mem_warn": 80.0,
            "disk_warn": 85.0,
            "cpu_crit": 90.0,
            "mem_crit": 92.0,
            "disk_crit": 95.0,
            "cooldown_seconds": self.alert_cooldown_seconds,
            "retention_days": self.retention_days,
            "webhook_url": "",
        }
        self._fallback_alerts: List[Dict[str, Any]] = []

    def add_log(self, message: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
        with self._lock:
            self._app_logs.append(line)
            if len(self._app_logs) > 250:
                self._app_logs = self._app_logs[-250:]

    def get_app_logs(self, lines: int = 80) -> List[str]:
        with self._lock:
            return ["=== WSL2 Dashboard Activity Log ==="] + self._app_logs[-lines:]

    def update_config(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        database: Optional[str] = None,
    ) -> None:
        if host:
            self.host = host.strip()
        if port:
            self.port = int(port)
        if user:
            self.user = user.strip()
        if password is not None and password != "":
            self.password = password
        if database:
            self.database = database.strip()
        self.add_log(f"Updated VM DB config -> {self.host}:{self.port}/{self.database} (user={self.user})")

    def _vm_rpc(
        self,
        action: str,
        payload: Optional[Dict[str, Any]] = None,
        limit: int = 15,
        timeout: float = 1.8,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((self.host, self.port))
            banner = sock.recv(64).decode("latin1", errors="ignore").strip()
            if "Ubuntu-VM-SQL" in banner:
                req: Dict[str, Any] = {
                    "action": action,
                    "user": self.user,
                    "password": self.password,
                    "database": self.database,
                    "payload": payload or {},
                    "limit": limit,
                }
                if extra:
                    req.update(extra)
                sock.sendall(json.dumps(req).encode("utf-8") + b"\n")
                resp_raw = b""
                while not resp_raw.endswith(b"\n"):
                    chunk = sock.recv(8192)
                    if not chunk:
                        break
                    resp_raw += chunk
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                out = json.loads(resp_raw.decode("utf-8"))
                out["latency_ms"] = latency_ms
                out["banner"] = banner
                return out
            return {"ok": False, "not_rpc": True, "banner": banner}
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {"ok": False, "error": str(exc), "latency_ms": latency_ms}
        finally:
            sock.close()

    def get_status(self) -> Dict[str, Any]:
        rpc = self._vm_rpc("status")
        if rpc.get("ok"):
            return {
                "host": self.host,
                "port": self.port,
                "user": self.user,
                "database": self.database,
                "tcp_reachable": True,
                "db_authenticated": True,
                "mysql_authenticated": True,
                "driver_installed": True,
                "latency_ms": rpc.get("latency_ms", 1.0),
                "mode": f"VM SQLite DB Connected ({rpc.get('vm_hostname', 'vm')})",
                "stored_snapshots": int(rpc.get("count", 0)),
                "db_size_kb": float(rpc.get("db_size_kb", 0.0)),
                "error": None,
            }
        with self._lock:
            buffered_count = len(self._memory_buffer)
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "database": self.database,
            "tcp_reachable": bool(rpc.get("banner")),
            "db_authenticated": False,
            "mysql_authenticated": False,
            "driver_installed": True,
            "latency_ms": rpc.get("latency_ms", 0.0),
            "mode": "Local Fallback Buffer",
            "stored_snapshots": buffered_count,
            "db_size_kb": 0.0,
            "error": rpc.get("error"),
        }

    def get_vm_metrics(self) -> Optional[Dict[str, Any]]:
        rpc = self._vm_rpc("host_metrics", timeout=2.5)
        if rpc.get("ok") and isinstance(rpc.get("metrics"), dict):
            return rpc["metrics"]
        return None

    def get_vm_logs(self, lines: int = 80) -> List[str]:
        rpc = self._vm_rpc("logs", payload={"lines": lines}, timeout=2.5)
        if rpc.get("ok") and isinstance(rpc.get("lines"), list):
            return rpc["lines"]
        return [f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Unable to fetch VM logs: {rpc.get('error', 'VM unreachable')}"]

    def signal_vm_process(self, pid: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("process_signal", payload={"pid": pid}, timeout=2.0)
        self.add_log(f"Process SIGTERM (vm pid={pid}): {'OK' if rpc.get('ok') else rpc.get('error', 'failed')}")
        return rpc

    def _dispatch_webhook(self, url: str, event: Dict[str, Any]) -> Dict[str, Any]:
        target = (url or "").strip()
        if not target or not target.startswith(("http://", "https://")):
            return {"ok": False, "error": "Webhook URL must start with http:// or https://"}
        summary = f"[{event.get('severity', 'INFO')}] {event.get('server_name', 'Server')} — {event.get('metric_name', 'Alert')}: {event.get('message', '')}"
        body = json.dumps({
            "content": summary,
            "text": summary,
            "source": "server-monitoring-dashboard",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
        }).encode("utf-8")
        req = urllib.request.Request(
            target,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "ServerMonitor/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                code = resp.getcode()
                self.add_log(f"Webhook delivered (HTTP {code}) for {event.get('metric_name')}")
                return {"ok": True, "status": code}
        except urllib.error.HTTPError as exc:
            self.add_log(f"Webhook HTTP error {exc.code}: {exc.reason}")
            return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
        except Exception as exc:
            self.add_log(f"Webhook error: {exc}")
            return {"ok": False, "error": str(exc)}

    def _fire_webhooks_async(self, events: List[Dict[str, Any]]) -> None:
        if not events:
            return
        url = str(self._fallback_rules.get("webhook_url") or "").strip()
        if not url:
            return
        for ev in events:
            t = threading.Thread(target=self._dispatch_webhook, args=(url, ev), daemon=True)
            t.start()

    def test_webhook(self, webhook_url: Optional[str] = None) -> Dict[str, Any]:
        url = (webhook_url if webhook_url is not None else self._fallback_rules.get("webhook_url", "")).strip()
        return self._dispatch_webhook(
            url,
            {
                "event": "test",
                "server_name": "Server Monitor",
                "severity": "INFO",
                "metric_name": "Webhook Connectivity Test",
                "metric_value": "OK",
                "message": "Test notification from WSL2 + VirtualBox VM Server Monitoring Console.",
            },
        )

    def run_health_checks(self, live_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        rpc = self._vm_rpc("get_state")
        if rpc.get("ok"):
            servers = rpc.get("servers", [])
            services = rpc.get("services", [])
            if isinstance(rpc.get("rules"), dict):
                self._fallback_rules.update(rpc["rules"])
        else:
            with self._lock:
                servers = list(self._fallback_servers)
                services = list(self._fallback_services)

        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        service_checks_batch: List[Dict[str, Any]] = []
        service_recoveries: List[Dict[str, Any]] = []
        down_alerts: List[Dict[str, Any]] = []
        ports_by_ip: Dict[str, List[int]] = {}

        for svc in services:
            sid = int(svc["id"])
            host = svc["host"]
            port = int(svc["port"])
            muted = bool(svc.get("muted", False))
            ports_by_ip.setdefault(host, [])
            if port not in ports_by_ip[host]:
                ports_by_ip[host].append(port)

            probe = check_tcp_port(host, port, timeout=1.0)
            new_status = probe["status"]
            latency_ms = probe["latency_ms"]

            with self._lock:
                prev_cached = self._service_checks.get(sid, {}).get("status")
            db_prev = svc.get("status")
            prev_status = prev_cached or (db_prev if db_prev in ("ONLINE", "OFFLINE") else None)

            if not muted:
                if prev_status == "ONLINE" and new_status == "OFFLINE":
                    down_alerts.append({
                        "server_name": host,
                        "severity": "CRITICAL",
                        "metric_name": f"Service: {svc['service_name']}",
                        "metric_value": f"{host}:{port} DOWN",
                        "message": f"Service '{svc['service_name']}' ({host}:{port}) went DOWN (TCP check failed).",
                    })
                elif prev_status == "OFFLINE" and new_status == "ONLINE":
                    detail = f"{latency_ms} ms" if latency_ms is not None else "port reachable"
                    service_recoveries.append({
                        "metric_name": f"Service: {svc['service_name']}",
                        "detail": detail,
                    })

            check_row = {
                "id": sid,
                "status": new_status,
                "latency_ms": latency_ms,
                "last_checked": now_str,
            }
            with self._lock:
                self._service_checks[sid] = check_row
                for fsvc in self._fallback_services:
                    if fsvc["id"] == sid:
                        fsvc["checks_total"] = int(fsvc.get("checks_total", 0)) + 1
                        if new_status == "ONLINE":
                            fsvc["checks_ok"] = int(fsvc.get("checks_ok", 0)) + 1
                        hist = list(fsvc.get("latency_history", []))
                        hist.append(latency_ms)
                        fsvc["latency_history"] = hist[-20:]
            service_checks_batch.append(check_row)

        server_checks_batch: List[Dict[str, Any]] = []
        local_ips = {"127.0.0.1", "localhost", live_snapshot["host"].get("wsl_ip", "")}
        for srv in servers:
            srv_id = int(srv["id"])
            ip = srv["ip_address"]
            with self._lock:
                prev_seen = self._server_checks.get(srv_id, {}).get("last_seen")
            if not prev_seen:
                prev_seen = srv.get("last_seen")

            if ip in local_ips:
                probe = check_tcp_port("127.0.0.1", self.app_port, timeout=0.5)
                status = "ONLINE"
                latency_ms = probe["latency_ms"]
                last_seen = now_str
            else:
                candidate_ports: List[int] = []
                if ip == self.host:
                    candidate_ports.append(self.port)
                for p in ports_by_ip.get(ip, []):
                    if p not in candidate_ports:
                        candidate_ports.append(p)
                if not candidate_ports:
                    candidate_ports = [22, 80, 443]

                status = "OFFLINE"
                latency_ms = None
                for p in candidate_ports:
                    probe = check_tcp_port(ip, p, timeout=0.5)
                    if probe["status"] == "ONLINE":
                        status = "ONLINE"
                        latency_ms = probe["latency_ms"]
                        break
                last_seen = now_str if status == "ONLINE" else prev_seen

            srv_row = {
                "id": srv_id,
                "status": status,
                "latency_ms": latency_ms,
                "last_seen": last_seen,
            }
            with self._lock:
                self._server_checks[srv_id] = srv_row
            server_checks_batch.append(srv_row)

        with self._lock:
            self._pending_server_checks = server_checks_batch
            self._pending_service_checks = service_checks_batch
            self._pending_service_recoveries.extend(service_recoveries)

        for alert_payload in down_alerts:
            self.create_alert(alert_payload)

        return {
            "servers_checked": len(server_checks_batch),
            "services_checked": len(service_checks_batch),
        }

    def probe_now(self, live_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        summary = self.run_health_checks(live_snapshot)
        with self._lock:
            srv_checks = list(self._pending_server_checks)
            svc_checks = list(self._pending_service_checks)
            svc_recoveries = list(self._pending_service_recoveries)
            self._pending_server_checks = []
            self._pending_service_checks = []
            self._pending_service_recoveries = []
        extra = {
            "server_checks": srv_checks,
            "service_checks": svc_checks,
            "service_recoveries": svc_recoveries,
        }
        rpc = self._vm_rpc("save_checks", extra=extra)
        self.add_log(f"On-demand probe completed ({summary['servers_checked']} servers, {summary['services_checked']} services)")
        return {"ok": True, "persisted": bool(rpc.get("ok")), **summary}

    def get_dashboard_state(
        self,
        live_snapshot: Dict[str, Any],
        vm_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rpc = self._vm_rpc("get_state")
        if rpc.get("ok"):
            servers = rpc.get("servers", [])
            services = rpc.get("services", [])
            rules = rpc.get("rules", self._fallback_rules)
            self._fallback_rules.update(rules)
            alerts = rpc.get("alerts", [])
        else:
            with self._lock:
                servers = list(self._fallback_servers)
                services = list(self._fallback_services)
                rules = dict(self._fallback_rules)
                alerts = [
                    {k: v for k, v in a.items() if k != "_created_ts"}
                    for a in reversed(self._fallback_alerts[-30:])
                ]

        local_ips = {"127.0.0.1", "localhost", live_snapshot["host"].get("wsl_ip", "")}
        vm_hostname = vm_snapshot["host"]["hostname"] if vm_snapshot else None
        enriched_servers = []
        with self._lock:
            srv_cache = dict(self._server_checks)
            svc_cache = dict(self._service_checks)

        for srv in servers:
            s = dict(srv)
            sid = int(s["id"])
            chk = srv_cache.get(sid)
            is_local = s["ip_address"] in local_ips
            is_vm = (s["ip_address"] == self.host) or (vm_hostname is not None and s["hostname"] == vm_hostname)

            if chk:
                s["status"] = chk["status"]
                s["latency_ms"] = chk["latency_ms"]
                s["last_seen"] = chk["last_seen"]
            else:
                s["status"] = s.get("status") or "UNCHECKED"
                s["latency_ms"] = s.get("latency_ms")
                s["last_seen"] = s.get("last_seen")

            if is_local and s["status"] == "ONLINE":
                s["cpu_percent"] = live_snapshot["cpu_percent"]
                s["mem_percent"] = live_snapshot["memory"]["percent"]
                s["disk_percent"] = live_snapshot["disk"]["percent"]
                s["uptime_seconds"] = live_snapshot["host"]["uptime_seconds"]
                s["node_id"] = "wsl"
            elif is_vm and vm_snapshot is not None:
                s["status"] = "ONLINE"
                s["cpu_percent"] = vm_snapshot["cpu_percent"]
                s["mem_percent"] = vm_snapshot["memory"]["percent"]
                s["disk_percent"] = vm_snapshot["disk"]["percent"]
                s["uptime_seconds"] = vm_snapshot["host"]["uptime_seconds"]
                s["os_type"] = vm_snapshot["host"]["distro"]
                s["node_id"] = "vm"
            else:
                s["cpu_percent"] = None
                s["mem_percent"] = None
                s["disk_percent"] = None
                s["uptime_seconds"] = None
                s["node_id"] = None
            enriched_servers.append(s)

        enriched_services = []
        for svc in services:
            item = dict(svc)
            sid = int(item["id"])
            chk = svc_cache.get(sid)
            if chk:
                item["status"] = chk["status"]
                item["latency_ms"] = chk["latency_ms"]
                item["last_checked"] = chk["last_checked"]
            else:
                item["status"] = item.get("status") or "UNCHECKED"
                item["latency_ms"] = item.get("latency_ms")
                item["last_checked"] = item.get("last_checked")
            total_c = int(item.get("checks_total", 0))
            ok_c = int(item.get("checks_ok", 0))
            if item.get("uptime_percent") is None and total_c > 0:
                item["uptime_percent"] = round((ok_c / total_c) * 100.0, 1)
            enriched_services.append(item)

        return {
            "servers": enriched_servers,
            "services": enriched_services,
            "rules": rules,
            "alerts": alerts,
        }

    def add_server(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "name": data.get("name", "Custom Server").strip(),
            "hostname": data.get("hostname", "node.local").strip(),
            "ip_address": data.get("ip_address", "127.0.0.1").strip(),
            "environment": data.get("environment", "Production").strip(),
            "os_type": data.get("os_type", "Ubuntu Linux").strip(),
            "role": data.get("role", "Application Server").strip(),
            "muted": False,
        }
        rpc = self._vm_rpc("add_server", payload=payload)
        if not rpc.get("ok"):
            with self._lock:
                payload["id"] = self._next_server_id
                self._next_server_id += 1
                self._fallback_servers.append(payload)
        self.add_log(f"Registered server '{payload['name']}' ({payload['ip_address']})")
        return rpc

    def update_server(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sid = int(data.get("id", 0))
        payload: Dict[str, Any] = {"id": sid}
        for k in ("name", "hostname", "ip_address", "environment", "os_type", "role", "muted"):
            if k in data:
                payload[k] = data[k]
        rpc = self._vm_rpc("update_server", payload=payload)
        with self._lock:
            for s in self._fallback_servers:
                if s["id"] == sid:
                    for k, v in payload.items():
                        if k != "id":
                            s[k] = v
        self.add_log(f"Updated server #{sid}")
        return rpc if rpc.get("ok") else {"ok": True, "fallback": True}

    def delete_server(self, server_id: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("delete_server", payload={"id": server_id})
        with self._lock:
            self._fallback_servers = [s for s in self._fallback_servers if s["id"] != server_id]
            self._server_checks.pop(server_id, None)
        self.add_log(f"Removed server #{server_id}")
        return rpc

    def add_service(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "service_name": data.get("service_name", "Custom TCP Service").strip(),
            "host": data.get("host", "127.0.0.1").strip(),
            "port": int(data.get("port", 80)),
            "protocol": data.get("protocol", "TCP").strip(),
            "muted": False,
            "checks_total": 0,
            "checks_ok": 0,
            "latency_history": [],
        }
        rpc = self._vm_rpc("add_service", payload=payload)
        if not rpc.get("ok"):
            with self._lock:
                payload["id"] = self._next_service_id
                self._next_service_id += 1
                self._fallback_services.append(payload)
        self.add_log(f"Added port check '{payload['service_name']}' ({payload['host']}:{payload['port']})")
        return rpc

    def update_service(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sid = int(data.get("id", 0))
        payload: Dict[str, Any] = {"id": sid}
        for k in ("service_name", "host", "port", "protocol", "muted"):
            if k in data:
                payload[k] = data[k]
        rpc = self._vm_rpc("update_service", payload=payload)
        with self._lock:
            for s in self._fallback_services:
                if s["id"] == sid:
                    for k, v in payload.items():
                        if k != "id":
                            s[k] = v
        self.add_log(f"Updated port check #{sid}")
        return rpc if rpc.get("ok") else {"ok": True, "fallback": True}

    def delete_service(self, service_id: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("delete_service", payload={"id": service_id})
        with self._lock:
            self._fallback_services = [s for s in self._fallback_services if s["id"] != service_id]
            self._service_checks.pop(service_id, None)
        self.add_log(f"Removed port check #{service_id}")
        return rpc

    def update_rules(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "cpu_warn": float(data.get("cpu_warn", 75.0)),
            "mem_warn": float(data.get("mem_warn", 80.0)),
            "disk_warn": float(data.get("disk_warn", 85.0)),
            "cpu_crit": float(data.get("cpu_crit", 90.0)),
            "mem_crit": float(data.get("mem_crit", 92.0)),
            "disk_crit": float(data.get("disk_crit", 95.0)),
            "cooldown_seconds": max(0, int(data.get("cooldown_seconds", self.alert_cooldown_seconds))),
            "retention_days": max(1, int(data.get("retention_days", self.retention_days))),
            "webhook_url": str(data.get("webhook_url", "")).strip(),
        }
        self._fallback_rules = payload
        self.alert_cooldown_seconds = payload["cooldown_seconds"]
        self.retention_days = payload["retention_days"]
        self.add_log(
            f"Saved rules (CPU {payload['cpu_warn']}/{payload['cpu_crit']}%, RAM {payload['mem_warn']}/{payload['mem_crit']}%, Disk {payload['disk_warn']}/{payload['disk_crit']}%, cooldown={payload['cooldown_seconds']}s, retention={payload['retention_days']}d)"
        )
        return self._vm_rpc("update_rules", payload=payload)

    def _severity_rank(self, sev: str) -> int:
        s = (sev or "").upper()
        if s == "CRITICAL":
            return 2
        if s in ("WARN", "WARNING"):
            return 1
        return 0

    def _evaluate_fallback_alerts(self, entry: Dict[str, Any], now_ts: float) -> List[Dict[str, Any]]:
        server_name = entry["hostname"]
        checks = [
            ("CPU Load", float(entry["cpu_percent"]), float(self._fallback_rules["cpu_warn"]), float(self._fallback_rules.get("cpu_crit", 90.0)), "CPU usage"),
            ("Memory Usage", float(entry["mem_percent"]), float(self._fallback_rules["mem_warn"]), float(self._fallback_rules.get("mem_crit", 92.0)), "Memory usage"),
            ("Disk Usage", float(entry["disk_percent"]), float(self._fallback_rules["disk_warn"]), float(self._fallback_rules.get("disk_crit", 95.0)), "Disk usage"),
        ]
        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts))
        cooldown = int(self._fallback_rules.get("cooldown_seconds", self.alert_cooldown_seconds))
        events: List[Dict[str, Any]] = []

        with self._lock:
            for metric_name, val, warn_thr, crit_thr, label in checks:
                crit_eff = max(warn_thr, crit_thr)
                if val >= warn_thr:
                    severity = "CRITICAL" if val >= crit_eff else "WARN"
                    new_rank = self._severity_rank(severity)

                    open_alerts = [
                        a for a in self._fallback_alerts
                        if a["server_name"] == server_name
                        and a["metric_name"] == metric_name
                        and not a["acknowledged"]
                        and a.get("resolved_at") is None
                    ]
                    if open_alerts and self._severity_rank(open_alerts[-1]["severity"]) >= new_rank:
                        continue

                    if cooldown > 0:
                        recent_same_or_higher = any(
                            a["server_name"] == server_name
                            and a["metric_name"] == metric_name
                            and (now_ts - a.get("_created_ts", 0.0)) < cooldown
                            and self._severity_rank(a["severity"]) >= new_rank
                            for a in self._fallback_alerts
                        )
                        if recent_same_or_higher:
                            continue

                    aid = self._next_alert_id
                    self._next_alert_id += 1
                    thr_used = crit_eff if severity == "CRITICAL" else warn_thr
                    msg = f"{label} {val:.1f}% exceeded {severity.lower()} threshold {thr_used:.1f}%"
                    self._fallback_alerts.append({
                        "id": aid,
                        "server_name": server_name,
                        "severity": severity,
                        "metric_name": metric_name,
                        "metric_value": f"{val:.1f}%",
                        "message": msg,
                        "acknowledged": False,
                        "created_at": now_str,
                        "resolved_at": None,
                        "auto_resolved": False,
                        "_created_ts": now_ts,
                    })
                    events.append({
                        "event": "alert",
                        "server_name": server_name,
                        "severity": severity,
                        "metric_name": metric_name,
                        "metric_value": f"{val:.1f}%",
                        "message": msg,
                    })
                    if len(self._fallback_alerts) > 100:
                        self._fallback_alerts = self._fallback_alerts[-100:]
                else:
                    for a in self._fallback_alerts:
                        if (
                            a["server_name"] == server_name
                            and a["metric_name"] == metric_name
                            and not a["acknowledged"]
                            and a.get("resolved_at") is None
                        ):
                            a["acknowledged"] = True
                            a["auto_resolved"] = True
                            a["resolved_at"] = now_str
                            a["message"] = f"{a['message']} — Recovered ({val:.1f}% < {warn_thr:.1f}%)"
                            events.append({
                                "event": "recovered",
                                "server_name": server_name,
                                "severity": "RECOVERED",
                                "metric_name": metric_name,
                                "metric_value": f"{val:.1f}%",
                                "message": a["message"],
                            })
        return events

    def create_alert(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "server_name": data.get("server_name", "Primary App Node"),
            "severity": data.get("severity", "WARN"),
            "metric_name": data.get("metric_name", "Manual Test Alert"),
            "metric_value": data.get("metric_value", "Threshold Check"),
            "message": data.get("message", "Operator triggered a test alert event."),
        }
        rpc = self._vm_rpc("create_alert", payload=payload)
        self.add_log(f"Alert [{payload['severity']}] {payload['server_name']} — {payload['metric_name']}: {payload['message']}")
        self._fire_webhooks_async([{"event": "alert", **payload}])
        if not rpc.get("ok"):
            now_ts = time.time()
            with self._lock:
                aid = self._next_alert_id
                self._next_alert_id += 1
                self._fallback_alerts.append({
                    "id": aid,
                    "server_name": payload["server_name"],
                    "severity": payload["severity"],
                    "metric_name": payload["metric_name"],
                    "metric_value": payload["metric_value"],
                    "message": payload["message"],
                    "acknowledged": False,
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts)),
                    "resolved_at": None,
                    "auto_resolved": False,
                    "_created_ts": now_ts,
                })
            return {"ok": True, "id": aid, "fallback": True}
        return rpc

    def ack_alert(self, alert_id: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("ack_alert", payload={"id": alert_id})
        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with self._lock:
            for a in self._fallback_alerts:
                if a["id"] == alert_id:
                    a["acknowledged"] = True
                    if not a.get("resolved_at"):
                        a["resolved_at"] = now_str
        self.add_log(f"Resolved alert #{alert_id}")
        if not rpc.get("ok"):
            return {"ok": True, "fallback": True}
        return rpc

    def ack_all_alerts(self) -> Dict[str, Any]:
        rpc = self._vm_rpc("ack_all_alerts")
        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with self._lock:
            for a in self._fallback_alerts:
                if not a["acknowledged"]:
                    a["acknowledged"] = True
                    if not a.get("resolved_at"):
                        a["resolved_at"] = now_str
        self.add_log("Resolved all active alerts")
        return rpc if rpc.get("ok") else {"ok": True, "fallback": True}

    def prune_now(self, retention_days: Optional[int] = None) -> Dict[str, Any]:
        days = max(1, int(retention_days or self.retention_days))
        rpc = self._vm_rpc("prune_now", payload={"retention_days": days})
        cutoff_ts = time.time() - (days * 86400)
        with self._lock:
            before = len(self._memory_buffer)
            self._memory_buffer = [r for r in self._memory_buffer if r.get("_recorded_ts", 0) >= cutoff_ts]
            local_deleted = before - len(self._memory_buffer)
        self.add_log(f"Retention prune ran (keep {days}d, vm_deleted={rpc.get('deleted', 0)}, local_deleted={local_deleted})")
        if rpc.get("ok"):
            return rpc
        return {"ok": True, "deleted": local_deleted, "remaining": len(self._memory_buffer), "fallback": True}

    def record_snapshot(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        now_ts = time.time()
        with self._lock:
            buf_id = self._next_buffer_id
            self._next_buffer_id += 1

        entry = {
            "id": buf_id,
            "hostname": snapshot["host"]["hostname"],
            "cpu_percent": snapshot["cpu_percent"],
            "load_1m": snapshot["host"]["load_avg"][0],
            "mem_used_mb": snapshot["memory"]["used_mb"],
            "mem_total_mb": snapshot["memory"]["total_mb"],
            "mem_percent": snapshot["memory"]["percent"],
            "disk_used_gb": snapshot["disk"]["used_gb"],
            "disk_total_gb": snapshot["disk"]["total_gb"],
            "disk_percent": snapshot["disk"]["percent"],
            "process_count": len(snapshot["processes"]),
            "recorded_at": snapshot["timestamp"],
            "storage_target": "wsl_buffer",
        }

        with self._lock:
            srv_checks = list(self._pending_server_checks)
            svc_checks = list(self._pending_service_checks)
            svc_recoveries = list(self._pending_service_recoveries)
            self._pending_server_checks = []
            self._pending_service_checks = []
            self._pending_service_recoveries = []

        extra_payload: Dict[str, Any] = {
            "retention_days": self.retention_days,
            "cooldown_seconds": self.alert_cooldown_seconds,
        }
        if srv_checks:
            extra_payload["server_checks"] = srv_checks
        if svc_checks:
            extra_payload["service_checks"] = svc_checks
        if svc_recoveries:
            extra_payload["service_recoveries"] = svc_recoveries

        rpc = self._vm_rpc("insert", payload=entry, extra=extra_payload)
        if rpc.get("ok"):
            entry["id"] = int(rpc.get("id", entry["id"]))
            entry["storage_target"] = "vm_sqlite"
            self._fire_webhooks_async(rpc.get("alert_events") or [])
        else:
            evts = self._evaluate_fallback_alerts(entry, now_ts)
            self._fire_webhooks_async(evts)
            if svc_recoveries:
                now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts))
                with self._lock:
                    for rec in svc_recoveries:
                        for a in self._fallback_alerts:
                            if (
                                a["metric_name"] == rec["metric_name"]
                                and not a["acknowledged"]
                                and a.get("resolved_at") is None
                            ):
                                a["acknowledged"] = True
                                a["auto_resolved"] = True
                                a["resolved_at"] = now_str
                                a["message"] = f"{a['message']} — Recovered ({rec.get('detail', 'port reachable')})"

        stored_item = dict(entry)
        stored_item["_recorded_ts"] = now_ts
        cutoff_ts = now_ts - (self.retention_days * 86400)
        with self._lock:
            self._memory_buffer.append(stored_item)
            self._memory_buffer = [
                row for row in self._memory_buffer if row.get("_recorded_ts", now_ts) >= cutoff_ts
            ][-3000:]
        return entry

    def get_recent_snapshots(self, limit: int = 15, minutes: Optional[int] = None) -> List[Dict[str, Any]]:
        extra: Optional[Dict[str, Any]] = {"minutes": int(minutes)} if minutes and int(minutes) > 0 else None
        rpc = self._vm_rpc("select", limit=limit, extra=extra)
        if rpc.get("ok") and "rows" in rpc:
            return [
                {
                    "id": r[0],
                    "hostname": r[1],
                    "cpu_percent": float(r[2]),
                    "load_1m": float(r[3]),
                    "mem_used_mb": int(r[4]),
                    "mem_total_mb": int(r[5]),
                    "mem_percent": float(r[6]),
                    "disk_used_gb": float(r[7]),
                    "disk_total_gb": float(r[8]),
                    "disk_percent": float(r[9]),
                    "process_count": int(r[10]),
                    "recorded_at": r[11],
                    "storage_target": "vm_sqlite",
                }
                for r in rpc["rows"]
            ]
        cutoff_ts = (time.time() - int(minutes) * 60) if minutes and int(minutes) > 0 else None
        with self._lock:
            rows = list(self._memory_buffer)
        if cutoff_ts is not None:
            rows = [r for r in rows if r.get("_recorded_ts", 0) >= cutoff_ts]
        result = []
        for r in reversed(rows[-limit:]):
            clean = {k: v for k, v in r.items() if k != "_recorded_ts"}
            result.append(clean)
        return result

    def get_analytics(self, minutes: int = 1440, host_filter: str = "all") -> Dict[str, Any]:
        rpc = self._vm_rpc(
            "analytics",
            payload={"minutes": int(minutes), "host": host_filter or "all"},
            timeout=3.0,
        )
        if rpc.get("ok"):
            return rpc

        # Offline fallback analytics from local memory buffer
        cutoff_ts = time.time() - max(15, int(minutes)) * 60
        with self._lock:
            all_rows = [r for r in self._memory_buffer if r.get("_recorded_ts", 0) >= cutoff_ts]
            rules = dict(self._fallback_rules)
            alerts = [a for a in self._fallback_alerts if a.get("_created_ts", 0) >= cutoff_ts]
            services = list(self._fallback_services)

        hosts = sorted({r["hostname"] for r in all_rows})
        rows = [r for r in all_rows if host_filter == "all" or r["hostname"] == host_filter]

        def stats(vals: List[float]) -> Dict[str, Any]:
            if not vals:
                return {"min": 0.0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "stddev": 0.0, "current": 0.0}
            sv = sorted(vals)
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            def pct(q: float) -> float:
                pos = (len(sv) - 1) * (q / 100.0)
                lo = int(math.floor(pos))
                hi = min(len(sv) - 1, lo + 1)
                return round(sv[lo] + (sv[hi] - sv[lo]) * (pos - lo), 2)
            return {
                "min": round(sv[0], 2),
                "avg": round(mean, 2),
                "p50": pct(50.0),
                "p95": pct(95.0),
                "p99": pct(99.0),
                "max": round(sv[-1], 2),
                "stddev": round(math.sqrt(var), 2),
                "current": round(vals[-1], 2),
            }

        cpus = [float(r["cpu_percent"]) for r in rows]
        mems = [float(r["mem_percent"]) for r in rows]
        disks = [float(r["disk_percent"]) for r in rows]
        loads = [float(r["load_1m"]) for r in rows]
        cpu_s, mem_s, disk_s, load_s = stats(cpus), stats(mems), stats(disks), stats(loads)

        timeline = [
            {
                "ts": r["recorded_at"],
                "avg_cpu": round(float(r["cpu_percent"]), 1),
                "max_cpu": round(float(r["cpu_percent"]), 1),
                "avg_mem": round(float(r["mem_percent"]), 1),
                "max_mem": round(float(r["mem_percent"]), 1),
                "avg_disk": round(float(r["disk_percent"]), 1),
                "samples": 1,
                "has_anomaly": False,
            }
            for r in rows[-36:]
        ]

        bands = [("0-10%", 0, 10), ("10-25%", 10, 25), ("25-50%", 25, 50), ("50-75%", 50, 75), ("75-90%", 75, 90), ("90-100%", 90, 101)]
        cpu_hist = [sum(1 for c in cpus if lo <= c < hi) for _, lo, hi in bands]
        mem_hist = [sum(1 for m in mems if lo <= m < hi) for _, lo, hi in bands]

        host_comparison = []
        for hname in hosts:
            hrows = [r for r in all_rows if r["hostname"] == hname]
            cs = stats([float(r["cpu_percent"]) for r in hrows])
            ms = stats([float(r["mem_percent"]) for r in hrows])
            ds = stats([float(r["disk_percent"]) for r in hrows])
            ls = stats([float(r["load_1m"]) for r in hrows])
            host_comparison.append({
                "hostname": hname,
                "samples": len(hrows),
                "avg_cpu": cs["avg"],
                "p95_cpu": cs["p95"],
                "max_cpu": cs["max"],
                "avg_mem": ms["avg"],
                "p95_mem": ms["p95"],
                "max_mem": ms["max"],
                "avg_disk": ds["avg"],
                "avg_load": ls["avg"],
            })

        open_cnt = sum(1 for a in alerts if not a.get("acknowledged"))
        uptimes = [
            (s["checks_ok"] / s["checks_total"]) * 100.0
            for s in services
            if s.get("checks_total", 0) > 0
        ]
        svc_up = round(sum(uptimes) / len(uptimes), 1) if uptimes else 100.0
        score = max(0, min(100, int(round(100.0 - open_cnt * 12.0))))

        return {
            "ok": True,
            "fallback": True,
            "window_minutes": int(minutes),
            "host_filter": host_filter or "all",
            "hosts": hosts,
            "sample_count": len(rows),
            "rules": rules,
            "health_score": score,
            "health_label": "Optimal" if score >= 90 else "Healthy" if score >= 75 else "Degraded",
            "service_uptime_avg": svc_up,
            "percentiles": {"cpu": cpu_s, "mem": mem_s, "disk": disk_s, "load_1m": load_s},
            "timeline": timeline,
            "anomalies": [],
            "anomaly_count": 0,
            "distribution": {"labels": [b[0] for b in bands], "cpu_counts": cpu_hist, "mem_counts": mem_hist},
            "host_comparison": host_comparison,
            "forecast": {
                "mem": {"current": mem_s["current"], "warn_thr": rules["mem_warn"], "headroom": round(max(0.0, rules["mem_warn"] - mem_s["current"]), 1), "slope_per_hour": 0.0, "projected_24h": mem_s["current"], "hours_to_warn": None, "status": "Local buffer"},
                "disk": {"current": disk_s["current"], "warn_thr": rules["disk_warn"], "headroom": round(max(0.0, rules["disk_warn"] - disk_s["current"]), 1), "slope_per_hour": 0.0, "projected_24h": disk_s["current"], "hours_to_warn": None, "status": "Local buffer"},
            },
            "incidents": {
                "total": len(alerts),
                "open": open_cnt,
                "auto_recovered": sum(1 for a in alerts if a.get("auto_resolved")),
                "manual_resolved": sum(1 for a in alerts if a.get("acknowledged") and not a.get("auto_resolved")),
                "mttr_seconds": None,
                "by_severity": {
                    "CRITICAL": sum(1 for a in alerts if (a.get("severity") or "").upper() == "CRITICAL"),
                    "WARN": sum(1 for a in alerts if (a.get("severity") or "").upper() != "CRITICAL"),
                },
                "by_metric": [],
            },
        }
