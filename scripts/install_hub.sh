#!/bin/bash
# install_hub.sh - Installs VickyHome Hub v4.0 Unified Web App on http://192.168.1.47 (port 80)
# Never modifies or restarts any other service.
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
    echo "Run with sudo: sudo bash $0"
    exit 1
fi

SRC="/home/vicky/vickyhome-cinema"

echo "=========================================="
echo "  VickyHome Hub v4.0 Web App Installer"
echo "=========================================="

python3 -m py_compile "${SRC}/vickyhome-hub.py"
install -m 0755 "${SRC}/vickyhome-hub.py" /usr/local/bin/vickyhome-hub.py

if [ ! -f /etc/vickyhome-hub.conf ]; then
    install -m 0644 "${SRC}/vickyhome-hub.conf.example" /etc/vickyhome-hub.conf
fi

install -m 0644 "${SRC}/vickyhome-hub.service" /etc/systemd/system/vickyhome-hub.service
systemctl daemon-reload
systemctl enable vickyhome-hub.service
systemctl restart vickyhome-hub.service
sleep 2

echo "=== Service Status ==="
systemctl is-active vickyhome-hub.service
curl -sS --max-time 3 http://127.0.0.1/api/health || curl -sS --max-time 3 http://127.0.0.1:8888/api/health || true
echo ""
echo "=== Hub RAM ==="
ps -o pid,rss,pmem,cmd -p "$(pgrep -f /usr/local/bin/vickyhome-hub.py | head -n 1)" 2>/dev/null || true
echo ""
echo "VickyHome Hub v4.0 is LIVE! Open in any browser:"
echo "  Home LAN : http://192.168.1.47"
echo "  Tip      : Tap browser Menu -> Add to Home Screen to install as a Phone App!"
