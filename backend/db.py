#!/usr/bin/env python3
"""Database connector for the VirtualBox VM database supporting fleet servers, service checks, alerts, and snapshots."""

import json
import os
import socket
import threading
import time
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
        self._server_checks: Dict[int, Dict[str, Any]] = {}
        self._service_checks: Dict[int, Dict[str, Any]] = {}
        self._pending_server_checks: List[Dict[str, Any]] = []
        self._pending_service_checks: List[Dict[str, Any]] = []
        self._pending_service_recoveries: List[Dict[str, Any]] = []
        self._fallback_servers: List[Dict[str, Any]] = [
            {"id": 1, "name": "Primary App Node", "hostname": "ubuntu-wsl-node", "ip_address": "127.0.0.1", "environment": "Production", "os_type": "Ubuntu 22.04 LTS", "role": "Application Server"},
            {"id": 2, "name": "Primary Database VM", "hostname": "ubuntu-vm-db", "ip_address": "192.168.56.1", "environment": "Production", "os_type": "Ubuntu Server VM", "role": "SQLite Database Server"},
        ]
        self._fallback_services: List[Dict[str, Any]] = [
            {"id": 1, "service_name": "Dashboard HTTP Server", "host": "127.0.0.1", "port": 8080, "protocol": "HTTP"},
            {"id": 2, "service_name": "VM Database Server", "host": "192.168.56.1", "port": 3306, "protocol": "SQLite/TCP"},
            {"id": 3, "service_name": "VM SSH Gateway", "host": "192.168.56.1", "port": 2222, "protocol": "SSH/TCP"},
        ]
        self._fallback_rules: Dict[str, float] = {"cpu_warn": 75.0, "mem_warn": 80.0, "disk_warn": 85.0}
        self._fallback_alerts: List[Dict[str, Any]] = []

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

    def _vm_rpc(
        self,
        action: str,
        payload: Optional[Dict[str, Any]] = None,
        limit: int = 15,
        timeout: float = 1.5,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((self.host, self.port))
            banner = sock.recv(64).decode("latin1", errors="ignore").strip()
            if "Ubuntu-VM-SQL" in banner:
                req = {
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
                    chunk = sock.recv(4096)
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
                "mode": f"VM SQLite DB Connected ({rpc.get('vm_hostname', 'ubuntu-vm')})",
                "stored_snapshots": int(rpc.get("count", 0)),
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
            "error": rpc.get("error"),
        }

    def run_health_checks(self, live_snapshot: Dict[str, Any]) -> None:
        rpc = self._vm_rpc("get_state")
        if rpc.get("ok"):
            servers = rpc.get("servers", [])
            services = rpc.get("services", [])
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

            if prev_status == "ONLINE" and new_status == "OFFLINE":
                down_alerts.append(
                    {
                        "server_name": host,
                        "severity": "CRITICAL",
                        "metric_name": f"Service: {svc['service_name']}",
                        "metric_value": f"{host}:{port} DOWN",
                        "message": f"Service '{svc['service_name']}' ({host}:{port}) went DOWN (TCP check failed).",
                    }
                )
            elif prev_status == "OFFLINE" and new_status == "ONLINE":
                detail = f"{latency_ms} ms" if latency_ms is not None else "port reachable"
                service_recoveries.append(
                    {"metric_name": f"Service: {svc['service_name']}", "detail": detail}
                )

            check_row = {
                "id": sid,
                "status": new_status,
                "latency_ms": latency_ms,
                "last_checked": now_str,
            }
            with self._lock:
                self._service_checks[sid] = check_row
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

    def get_dashboard_state(self, live_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        rpc = self._vm_rpc("get_state")
        if rpc.get("ok"):
            servers = rpc.get("servers", [])
            services = rpc.get("services", [])
            rules = rpc.get("rules", self._fallback_rules)
            alerts = rpc.get("alerts", [])
        else:
            with self._lock:
                servers = list(self._fallback_servers)
                services = list(self._fallback_services)
                rules = self._fallback_rules
                alerts = [
                    {k: v for k, v in a.items() if k != "_created_ts"}
                    for a in reversed(self._fallback_alerts[-25:])
                ]

        local_ips = {"127.0.0.1", "localhost", live_snapshot["host"].get("wsl_ip", "")}
        enriched_servers = []
        with self._lock:
            srv_cache = dict(self._server_checks)
            svc_cache = dict(self._service_checks)

        for srv in servers:
            s = dict(srv)
            sid = int(s["id"])
            chk = srv_cache.get(sid)
            is_local = s["ip_address"] in local_ips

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
            else:
                s["cpu_percent"] = None
                s["mem_percent"] = None
                s["disk_percent"] = None
                s["uptime_seconds"] = None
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
        }
        rpc = self._vm_rpc("add_server", payload=payload)
        if not rpc.get("ok"):
            with self._lock:
                payload["id"] = self._next_server_id
                self._next_server_id += 1
                self._fallback_servers.append(payload)
        return rpc

    def delete_server(self, server_id: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("delete_server", payload={"id": server_id})
        with self._lock:
            self._fallback_servers = [s for s in self._fallback_servers if s["id"] != server_id]
            self._server_checks.pop(server_id, None)
        return rpc

    def add_service(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "service_name": data.get("service_name", "Custom TCP Service").strip(),
            "host": data.get("host", "127.0.0.1").strip(),
            "port": int(data.get("port", 80)),
            "protocol": data.get("protocol", "TCP").strip(),
        }
        rpc = self._vm_rpc("add_service", payload=payload)
        if not rpc.get("ok"):
            with self._lock:
                payload["id"] = self._next_service_id
                self._next_service_id += 1
                self._fallback_services.append(payload)
        return rpc

    def delete_service(self, service_id: int) -> Dict[str, Any]:
        rpc = self._vm_rpc("delete_service", payload={"id": service_id})
        with self._lock:
            self._fallback_services = [s for s in self._fallback_services if s["id"] != service_id]
            self._service_checks.pop(service_id, None)
        return rpc

    def update_rules(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "cpu_warn": float(data.get("cpu_warn", 75.0)),
            "mem_warn": float(data.get("mem_warn", 80.0)),
            "disk_warn": float(data.get("disk_warn", 85.0)),
        }
        self._fallback_rules = payload
        return self._vm_rpc("update_rules", payload=payload)

    def _severity_rank(self, sev: str) -> int:
        s = (sev or "").upper()
        if s == "CRITICAL":
            return 2
        if s in ("WARN", "WARNING"):
            return 1
        return 0

    def _evaluate_fallback_alerts(self, entry: Dict[str, Any], now_ts: float) -> None:
        server_name = entry["hostname"]
        checks = [
            ("CPU Load", float(entry["cpu_percent"]), float(self._fallback_rules["cpu_warn"]), "CPU usage"),
            ("Memory Usage", float(entry["mem_percent"]), float(self._fallback_rules["mem_warn"]), "Memory usage"),
            ("Disk Usage", float(entry["disk_percent"]), float(self._fallback_rules["disk_warn"]), "Disk usage"),
        ]
        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts))
        cooldown = self.alert_cooldown_seconds

        with self._lock:
            for metric_name, val, warn_thr, label in checks:
                crit_thr = min(95.0, warn_thr + 10.0)
                if val >= warn_thr:
                    severity = "CRITICAL" if val >= crit_thr else "WARN"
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
                    self._fallback_alerts.append(
                        {
                            "id": aid,
                            "server_name": server_name,
                            "severity": severity,
                            "metric_name": metric_name,
                            "metric_value": f"{val:.1f}%",
                            "message": f"{label} {val:.1f}% exceeded threshold {warn_thr:.1f}%",
                            "acknowledged": False,
                            "created_at": now_str,
                            "resolved_at": None,
                            "auto_resolved": False,
                            "_created_ts": now_ts,
                        }
                    )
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

    def create_alert(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "server_name": data.get("server_name", "Primary App Node"),
            "severity": data.get("severity", "WARN"),
            "metric_name": data.get("metric_name", "Manual Test Alert"),
            "metric_value": data.get("metric_value", "Threshold Check"),
            "message": data.get("message", "Operator triggered a test alert event."),
        }
        rpc = self._vm_rpc("create_alert", payload=payload)
        if not rpc.get("ok"):
            now_ts = time.time()
            with self._lock:
                aid = self._next_alert_id
                self._next_alert_id += 1
                self._fallback_alerts.append(
                    {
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
                    }
                )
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
        if not rpc.get("ok"):
            return {"ok": True, "fallback": True}
        return rpc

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
        else:
            self._evaluate_fallback_alerts(entry, now_ts)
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
