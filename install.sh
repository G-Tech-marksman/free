#!/usr/bin/env bash
# Install standalone host-metrics-agent on Ubuntu (no Server Manager required).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DEST="${HOST_METRICS_DEST:-/opt/host-metrics-agent}"
PORT="${HOST_METRICS_PORT:-9876}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y python3
fi

mkdir -p "$DEST"
install -m 0755 "$ROOT/host_metrics_agent.py" "$DEST/host_metrics_agent.py"
install -m 0644 "$ROOT/host-metrics-agent.service" /etc/systemd/system/host-metrics-agent.service

# Allow override port in the unit drop-in
mkdir -p /etc/systemd/system/host-metrics-agent.service.d
cat >/etc/systemd/system/host-metrics-agent.service.d/override.conf <<EOF
[Service]
Environment=HOST_METRICS_PORT=${PORT}
Environment=HOST_METRICS_BIND=0.0.0.0
EOF

systemctl daemon-reload
systemctl enable --now host-metrics-agent.service

if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi 'Status: active'; then
  ufw allow "${PORT}/tcp" comment 'host-metrics-agent' || true
fi

sleep 0.4
if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null; then
  echo "OK — host-metrics-agent listening on port ${PORT}"
  echo "APK Monitor → System gauges: host=<this-ip> port=${PORT}"
  echo "Probe: curl -s http://127.0.0.1:${PORT}/api/host-metrics | head -c 200"
else
  echo "Service installed but health check failed. Check: journalctl -u host-metrics-agent -n 50" >&2
  systemctl --no-pager --full status host-metrics-agent || true
  exit 1
fi
