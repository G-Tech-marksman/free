#!/usr/bin/env python3
"""
Standalone host metrics + database health for Ubuntu hosts WITHOUT Server Manager.

Exposes the same shape the Android APK expects:

  GET /api/host-metrics  ->  { "metrics": { ..., "database": { ... } } }
  GET /healthz           ->  { "ok": true, "service": "host-metrics-agent" }

Default bind: 0.0.0.0:9876 (override with HOST_METRICS_PORT / HOST_METRICS_BIND).
No panel login. Python 3 stdlib only.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

VERSION = "1.0.0"
DEFAULT_PORT = 9876
NETWORK_GAUGE_MBPS = 100.0

PORT_KIND = {
    5432: "postgres",
    3306: "mysql",
    27017: "mongo",
    6379: "redis",
    1433: "mssql",
    9200: "other",
}

SKIP_IFACE = (
    "lo",
    "docker",
    "veth",
    "br-",
    "virbr",
    "tun",
    "tap",
    "wg",
    "cni",
    "flannel",
    "cali",
    "nodelocal",
    "kube-",
    "tailscale",
    "zt",
)

_prev_cpu: tuple[float, float, float] | None = None  # idle, total, at
_prev_net: tuple[int, float] | None = None  # bytes, at


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_cpu_times() -> tuple[float, float]:
    idle = 0.0
    total = 0.0
    text = Path("/proc/stat").read_text(encoding="utf-8", errors="ignore")
    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()
        nums = [float(x) for x in parts[1:]]
        if len(nums) < 4:
            break
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0.0)
        total = sum(nums)
        break
    return idle, total


def cpu_percent() -> float | None:
    global _prev_cpu
    idle, total = _read_cpu_times()
    at = time.time()
    prev = _prev_cpu
    _prev_cpu = (idle, total, at)
    if not prev or total <= prev[1]:
        return None
    idle_d = idle - prev[0]
    total_d = total - prev[1]
    if total_d <= 0:
        return None
    used = 1.0 - (idle_d / total_d)
    return max(0.0, min(100.0, used * 100.0))


def read_meminfo() -> dict[str, float] | None:
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
        vals: dict[str, int] = {}
        for line in text.splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            num = rest.strip().split()[0]
            vals[key] = int(num) * 1024
        total = vals.get("MemTotal")
        available = vals.get("MemAvailable")
        if not total or available is None:
            return None
        used = max(0, total - available)
        return {
            "percent": max(0.0, min(100.0, (used / total) * 100.0)),
            "used": float(used),
            "total": float(total),
        }
    except OSError:
        return None


def read_storage() -> dict[str, float] | None:
    try:
        st = os.statvfs("/")
        total = float(st.f_blocks * st.f_frsize)
        free = float(st.f_bavail * st.f_frsize)
        if total <= 0:
            return None
        used = max(0.0, total - free)
        return {
            "percent": max(0.0, min(100.0, (used / total) * 100.0)),
            "used": used,
            "total": total,
        }
    except OSError:
        return None


def read_net_bytes() -> int | None:
    try:
        text = Path("/proc/net/dev").read_text(encoding="utf-8", errors="ignore")
        total = 0
        for line in text.splitlines():
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            iface = name.strip()
            if iface == "lo" or iface.startswith("docker") or iface.startswith("veth"):
                continue
            cols = rest.split()
            if len(cols) < 9:
                continue
            rx = int(cols[0])
            tx = int(cols[8])
            total += rx + tx
        return total
    except (OSError, ValueError):
        return None


def network_mbps() -> tuple[float | None, float | None]:
    global _prev_net
    bytes_now = read_net_bytes()
    now = time.time()
    if bytes_now is None:
        _prev_net = None
        return None, None
    prev = _prev_net
    _prev_net = (bytes_now, now)
    if not prev or now <= prev[1] or bytes_now < prev[0]:
        return None, None
    sec = now - prev[1]
    if sec <= 0:
        return None, None
    mbps = ((bytes_now - prev[0]) * 8) / (sec * 1_000_000)
    clamped = max(0.0, mbps)
    gauge = max(0.0, min(100.0, (clamped / NETWORK_GAUGE_MBPS) * 100.0))
    return clamped, gauge


def _skip_iface(name: str) -> bool:
    low = name.lower()
    for p in SKIP_IFACE:
        if low == p or low.startswith(p):
            return True
    return False


def _preferred_eth(name: str) -> bool:
    import re

    return bool(re.match(r"^(eth\d+|en[opsx].+)$", name, re.I))


def _oper_up(name: str) -> bool:
    base = Path("/sys/class/net") / name
    try:
        oper = (base / "operstate").read_text(encoding="utf-8").strip().lower()
        if oper == "up":
            return True
        if oper == "down":
            return False
        carrier = (base / "carrier").read_text(encoding="utf-8").strip()
        return carrier == "1"
    except OSError:
        return False


def _iface_addrs() -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    # Parse `ip -j addr` when available; else /sys names.
    try:
        raw = subprocess.check_output(
            ["ip", "-j", "addr"],
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        )
        data = json.loads(raw.decode("utf-8", errors="ignore"))
        for item in data:
            name = str(item.get("ifname") or "")
            if not name:
                continue
            ipv4: list[str] = []
            ipv6: list[str] = []
            for a in item.get("addr_info") or []:
                fam = a.get("family")
                local = a.get("local")
                if not local:
                    continue
                if fam == "inet":
                    ipv4.append(str(local))
                elif fam == "inet6" and not str(local).lower().startswith("fe80:"):
                    ipv6.append(str(local))
            out[name] = {"ipv4": ipv4, "ipv6": ipv6}
        return out
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        pass

    # Minimal fallback: list sys net names with empty addrs
    try:
        for name in os.listdir("/sys/class/net"):
            out[name] = {"ipv4": [], "ipv6": []}
    except OSError:
        pass
    return out


def list_host_nics() -> list[dict[str, Any]]:
    addrs = _iface_addrs()
    names = sorted(addrs.keys()) or sorted(
        n for n in (os.listdir("/sys/class/net") if Path("/sys/class/net").exists() else [])
    )

    def build(name: str) -> dict[str, Any]:
        info = addrs.get(name) or {"ipv4": [], "ipv6": []}
        ipv4 = list(info.get("ipv4") or [])
        ipv6 = list(info.get("ipv6") or [])
        return {
            "name": name,
            "up": _oper_up(name) or len(ipv4) > 0,
            "ipv4": ipv4,
            "ipv6": ipv6,
        }

    preferred = [
        build(n)
        for n in names
        if _preferred_eth(n) and not _skip_iface(n)
    ]
    if preferred:
        return preferred
    return [
        n
        for n in (build(x) for x in names if not _skip_iface(x))
        if n["ipv4"] or n["up"]
    ]


def parse_listening_ports() -> set[int]:
    ports: set[int] = set()

    def read(path: str) -> None:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return
        for line in text.splitlines()[1:]:
            cols = line.strip().split()
            if len(cols) < 4 or cols[3] != "0A":
                continue
            local = cols[1]
            hex_port = local.rsplit(":", 1)[-1]
            try:
                port = int(hex_port, 16)
            except ValueError:
                continue
            if port > 0:
                ports.add(port)

    read("/proc/net/tcp")
    read("/proc/net/tcp6")
    return ports


def tcp_open(port: int, host: str = "127.0.0.1") -> dict[str, Any]:
    started = time.time()
    try:
        with socket.create_connection((host, port), timeout=0.9):
            return {
                "ok": True,
                "latency_ms": int((time.time() - started) * 1000),
                "detail": f"TCP {host}:{port} open",
            }
    except OSError:
        return {
            "ok": False,
            "latency_ms": None,
            "detail": f"TCP {host}:{port} closed",
        }


def systemd_active(unit: str) -> bool | None:
    try:
        out = subprocess.check_output(
            ["systemctl", "is-active", unit],
            timeout=0.8,
            stderr=subprocess.DEVNULL,
        )
        state = out.decode("utf-8", errors="ignore").strip().lower()
        if state == "active":
            return True
        if state in ("inactive", "failed"):
            return False
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def get_host_db_health() -> dict[str, Any]:
    engines: list[dict[str, Any]] = []
    listening = parse_listening_ports()

    for port, kind in PORT_KIND.items():
        if port not in listening:
            continue
        tcp = tcp_open(port)
        engines.append(
            {
                "kind": kind,
                "name": f"{kind}:{port}",
                "status": "ok" if tcp["ok"] else "down",
                "detail": tcp["detail"],
                "latency_ms": tcp["latency_ms"],
            }
        )

    unit_hints = [
        ("postgresql", "postgres", 5432),
        ("mysql", "mysql", 3306),
        ("mariadb", "mariadb", 3306),
        ("mongod", "mongo", 27017),
        ("redis-server", "redis", 6379),
        ("redis", "redis", 6379),
    ]
    for unit, kind, port in unit_hints:
        if any(e["kind"] == kind for e in engines):
            continue
        active = systemd_active(unit)
        if active is None:
            continue
        if active:
            tcp = tcp_open(port)
            engines.append(
                {
                    "kind": kind,
                    "name": f"{kind}:{port}",
                    "status": "ok" if tcp["ok"] else "down",
                    "detail": tcp["detail"]
                    if tcp["ok"]
                    else f"{unit} active but {tcp['detail']}",
                    "latency_ms": tcp["latency_ms"],
                }
            )
        else:
            engines.append(
                {
                    "kind": kind,
                    "name": f"{kind} ({unit})",
                    "status": "down",
                    "detail": f"systemctl {unit} inactive",
                    "latency_ms": None,
                }
            )

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for e in engines:
        if e["name"] in seen:
            continue
        seen.add(e["name"])
        unique.append(e)

    engines_total = len(unique)
    engines_ok = sum(1 for e in unique if e["status"] == "ok")
    return {
        "ok": True if engines_total == 0 else engines_ok == engines_total,
        "engines": unique,
        "engines_ok": engines_ok,
        "engines_total": engines_total,
        "gauge_percent": (
            max(0.0, min(100.0, (engines_ok / engines_total) * 100.0))
            if engines_total > 0
            else None
        ),
        "sampled_at": _now_iso(),
    }


def get_host_metrics() -> dict[str, Any]:
    # Warm CPU/net deltas on first call after start
    mem = read_meminfo()
    storage = read_storage()
    cpu = cpu_percent()
    mbps, net_gauge = network_mbps()
    nics = list_host_nics()
    nics_up = sum(1 for n in nics if n.get("up"))
    nics_total = len(nics)
    return {
        "cpu_percent": cpu,
        "memory_percent": mem["percent"] if mem else None,
        "storage_percent": storage["percent"] if storage else None,
        "network_mbps": mbps,
        "network_gauge_percent": net_gauge,
        "memory_used_bytes": mem["used"] if mem else None,
        "memory_total_bytes": mem["total"] if mem else None,
        "storage_used_bytes": storage["used"] if storage else None,
        "storage_total_bytes": storage["total"] if storage else None,
        "nics": nics,
        "nics_up": nics_up,
        "nics_total": nics_total,
        "nics_gauge_percent": (
            max(0.0, min(100.0, (nics_up / nics_total) * 100.0))
            if nics_total > 0
            else None
        ),
        "database": get_host_db_health(),
        "hostname": socket.gethostname(),
        "sampled_at": _now_iso(),
        "agent": {"name": "host-metrics-agent", "version": VERSION},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"HostMetricsAgent/{VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep journald quiet unless verbose
        if os.environ.get("HOST_METRICS_VERBOSE"):
            super().log_message(fmt, *args)

    def _send(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Accept, Authorization, Cookie")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/healthz", "/api/healthz"):
            self._send(
                200,
                {
                    "ok": True,
                    "service": "host-metrics-agent",
                    "version": VERSION,
                },
            )
            return
        if path == "/api/host-metrics":
            # Double-sample CPU/net so first poll after idle isn't blank
            get_host_metrics()
            time.sleep(0.15)
            self._send(200, {"metrics": get_host_metrics()})
            return
        self._send(
            404,
            {
                "error": "Not found",
                "hint": "Use GET /api/host-metrics or /healthz",
            },
        )


def main() -> None:
    bind = os.environ.get("HOST_METRICS_BIND", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("HOST_METRICS_PORT", str(DEFAULT_PORT)))
    httpd = ThreadingHTTPServer((bind, port), Handler)
    print(
        f"host-metrics-agent {VERSION} listening on http://{bind}:{port}/api/host-metrics",
        flush=True,
    )
    httpd.serve_forever()


if __name__ == "__main__":
    main()
