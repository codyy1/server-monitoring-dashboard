#!/usr/bin/env python3
"""Linux / WSL2 real-time system telemetry collector reading directly from /proc and standard OS utilities."""

import os
import platform
import shutil
import signal
import socket
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

_PREV_CPU_TIMES: Optional[List[int]] = None
_PREV_CPU_CORES: Dict[str, List[int]] = {}
_PREV_NET_BYTES: Optional[Tuple[int, int]] = None
_PREV_NET_TS: Optional[float] = None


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


def get_cpu_metrics() -> Tuple[float, List[float]]:
    global _PREV_CPU_TIMES, _PREV_CPU_CORES
    overall, cores = _read_proc_stat()
    if not overall or len(overall) < 4:
        return 0.0, []
    if _PREV_CPU_TIMES is None:
        _PREV_CPU_TIMES = overall
        _PREV_CPU_CORES = cores
        time.sleep(0.08)
        overall, cores = _read_proc_stat()

    pct = _calc_cpu_delta(_PREV_CPU_TIMES, overall)
    per_core: List[float] = []
    for cname in sorted(cores.keys(), key=lambda c: int(c[3:])):
        per_core.append(_calc_cpu_delta(_PREV_CPU_CORES.get(cname, []), cores[cname]))

    _PREV_CPU_TIMES = overall
    _PREV_CPU_CORES = cores
    return pct, per_core


def get_memory_info() -> Dict[str, Any]:
    info: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if ":" in line:
                    k, v = line.split(":", 1)
                    parts = v.strip().split()
                    if parts and parts[0].isdigit():
                        info[k.strip()] = int(parts[0])
    except OSError:
        pass

    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
    used_kb = max(0, total_kb - avail_kb)
    swap_total_kb = info.get("SwapTotal", 0)
    swap_free_kb = info.get("SwapFree", 0)
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)

    total_mb = round(total_kb / 1024)
    used_mb = round(used_kb / 1024)
    pct = round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0

    return {
        "total_mb": total_mb,
        "used_mb": used_mb,
        "available_mb": round(avail_kb / 1024),
        "percent": pct,
        "swap_total_mb": round(swap_total_kb / 1024),
        "swap_used_mb": round(swap_used_kb / 1024),
    }


def get_disk_info(mount_path: str = "/") -> Dict[str, Any]:
    try:
        usage = shutil.disk_usage(mount_path)
        total_gb = round(usage.total / (1024 ** 3), 2)
        used_gb = round(usage.used / (1024 ** 3), 2)
        free_gb = round(usage.free / (1024 ** 3), 2)
        pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
        return {
            "mount": mount_path,
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "percent": pct,
        }
    except OSError:
        return {"mount": mount_path, "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "percent": 0.0}


def get_all_disks(limit: int = 6) -> List[Dict[str, Any]]:
    skip_fs = {
        "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2",
        "pstore", "securityfs", "debugfs", "tracefs", "configfs", "fusectl",
        "mqueue", "hugetlbfs", "autofs", "squashfs", "overlay", "nsfs", "binfmt_misc",
        "virtiofs", "plan9",
    }
    disks: List[Dict[str, Any]] = []
    seen_mounts = set()
    seen_stats = set()
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mnt, fstype = parts[0], parts[1], parts[2]
                if fstype in skip_fs or mnt in seen_mounts:
                    continue
                if mnt.startswith(("/proc", "/sys", "/dev", "/run", "/snap", "/usr/lib/wsl")):
                    continue
                if mnt.startswith("/mnt/wsl"):
                    continue
                try:
                    usage = shutil.disk_usage(mnt)
                    if usage.total <= 0:
                        continue
                    stat_key = (usage.total, usage.used)
                    if mnt != "/" and stat_key in seen_stats:
                        continue
                    seen_mounts.add(mnt)
                    seen_stats.add(stat_key)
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

    if not any(d["mount"] == "/" for d in disks):
        root = get_disk_info("/")
        root["fs_type"] = "ext4"
        disks.insert(0, root)
    else:
        disks.sort(key=lambda d: (0 if d["mount"] == "/" else 1, d["mount"]))
    return disks[:limit]


def get_network_info() -> Dict[str, Any]:
    global _PREV_NET_BYTES, _PREV_NET_TS
    rx_total = 0
    tx_total = 0
    interfaces: List[Dict[str, Any]] = []
    try:
        with open("/proc/net/dev", "r", encoding="utf-8") as fh:
            lines = fh.readlines()[2:]
            for line in lines:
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
    rx_rate_kbps = 0.0
    tx_rate_kbps = 0.0
    if _PREV_NET_BYTES is not None and _PREV_NET_TS is not None:
        dt = max(0.001, now - _PREV_NET_TS)
        rx_rate_kbps = round(max(0.0, (rx_total - _PREV_NET_BYTES[0]) / 1024.0 / dt), 1)
        tx_rate_kbps = round(max(0.0, (tx_total - _PREV_NET_BYTES[1]) / 1024.0 / dt), 1)

    _PREV_NET_BYTES = (rx_total, tx_total)
    _PREV_NET_TS = now

    return {
        "rx_total_mb": round(rx_total / (1024 * 1024), 2),
        "tx_total_mb": round(tx_total / (1024 * 1024), 2),
        "rx_rate_kbps": rx_rate_kbps,
        "tx_rate_kbps": tx_rate_kbps,
        "interfaces": interfaces,
    }


def get_top_processes(limit: int = 10) -> List[Dict[str, Any]]:
    processes: List[Dict[str, Any]] = []
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid,user,%cpu,%mem,rss,stat,comm,args", "--sort=-%cpu"],
            text=True,
            timeout=2,
        )
        lines = out.strip().splitlines()[1 : limit + 1]
        for line in lines:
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
    return processes


def signal_local_process(pid: int) -> Dict[str, Any]:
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


def get_local_system_logs(lines: int = 50) -> List[str]:
    result: List[str] = []
    try:
        out = subprocess.check_output(
            ["journalctl", "-n", str(min(100, max(10, lines))), "--no-pager", "-o", "short-iso"],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
        jlines = [l for l in out.splitlines() if l.strip()]
        if jlines:
            result.append("=== WSL2 journalctl (recent) ===")
            result.extend(jlines[-lines:])
    except Exception:
        pass
    return result


def get_host_summary() -> Dict[str, Any]:
    distro = "Linux (WSL2)"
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

    load_1, load_5, load_15 = (0.0, 0.0, 0.0)
    try:
        load_1, load_5, load_15 = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        pass

    ip_addr = "127.0.0.1"
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=1).strip()
        if out:
            ip_addr = out.split()[0]
    except Exception:
        pass

    wsl_gateway = "172.17.80.1"
    try:
        out = subprocess.check_output(["ip", "route", "show", "default"], text=True, timeout=1).strip()
        parts = out.split()
        if "via" in parts:
            wsl_gateway = parts[parts.index("via") + 1]
    except Exception:
        pass

    return {
        "hostname": socket.gethostname(),
        "distro": distro,
        "kernel": platform.release(),
        "cpu_cores": os.cpu_count() or 1,
        "uptime_seconds": uptime_sec,
        "load_avg": [load_1, load_5, load_15],
        "wsl_ip": ip_addr,
        "windows_host_gateway": wsl_gateway,
    }


def collect_snapshot() -> Dict[str, Any]:
    host = get_host_summary()
    cpu_pct, per_core = get_cpu_metrics()
    mem = get_memory_info()
    disks = get_all_disks(6)
    disk = next((d for d in disks if d["mount"] == "/"), get_disk_info("/"))
    net = get_network_info()
    procs = get_top_processes(10)

    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "host": host,
        "cpu_percent": cpu_pct,
        "cpu_per_core": per_core,
        "memory": mem,
        "disk": disk,
        "disks": disks,
        "network": net,
        "processes": procs,
    }
