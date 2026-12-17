# Host metrics agent (no Server Manager)

Small Ubuntu service for hosts that **do not** run the Server Manager panel.
Exposes the same API the Android APK System gauges poll:

```http
GET /api/host-metrics
```

Response includes CPU, memory, disk, network, NICs, and **`database`**
(Healthy/Unhealthy + engines: postgres, mysql, mongo, redis, mssql, …).

Default port: **9876**.

## GitHub (public)

| What | URL |
|------|-----|
| Folder | https://github.com/G-Tech-marksman/free/tree/main/host-metrics-agent |
| This README | https://github.com/G-Tech-marksman/free/blob/main/host-metrics-agent/README.md |
| Release | https://github.com/G-Tech-marksman/free/releases/tag/host-metrics-agent-v1.0.0 |
| Zip download | https://github.com/G-Tech-marksman/free/releases/download/host-metrics-agent-v1.0.0/host-metrics-agent-1.0.0.zip |

## Install from GitHub release (Ubuntu)

```bash
cd /tmp
curl -fsSL -o host-metrics-agent-1.0.0.zip \
  https://github.com/G-Tech-marksman/free/releases/download/host-metrics-agent-v1.0.0/host-metrics-agent-1.0.0.zip
unzip -o host-metrics-agent-1.0.0.zip -d host-metrics-agent
cd host-metrics-agent
sudo bash install.sh
sudo ufw allow 9876/tcp   # if UFW is active
```

Optional custom port:

```bash
sudo HOST_METRICS_PORT=9876 bash install.sh
```

Verify:

```bash
curl -s http://127.0.0.1:9876/healthz
curl -s http://127.0.0.1:9876/api/host-metrics | python3 -m json.tool | head
```

## Install from this folder (clone)

```bash
git clone https://github.com/G-Tech-marksman/free.git
cd free/host-metrics-agent
sudo bash install.sh
sudo ufw allow 9876/tcp
```

## Android APK

Monitor → System gauges → Add host:

- Host: Ubuntu IP
- Port: **9876**
- Scheme: http

No Server Manager login/session required.

## Uninstall

```bash
sudo systemctl disable --now host-metrics-agent
sudo rm -f /etc/systemd/system/host-metrics-agent.service
sudo rm -rf /etc/systemd/system/host-metrics-agent.service.d
sudo rm -rf /opt/host-metrics-agent
sudo systemctl daemon-reload
```
